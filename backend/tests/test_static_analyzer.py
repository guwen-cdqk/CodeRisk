import asyncio
import json
from difflib import unified_diff
from pathlib import Path

import pytest

from app.analyzers.analyzer import PythonCodeAnalyzer
from app.analyzers.python_ast import ASTLimits
from app.reviewers.fake import FakeReviewer
from app.schemas.models import AnalysisResult, ChangedFile, PullRequestData, ReviewTask
from app.services.contracts import CodeAnalyzer


def changed_file(
    old: str | None,
    new: str | None,
    *,
    path: str = "src/example.py",
    previous_path: str | None = None,
) -> ChangedFile:
    status = "renamed" if previous_path else "modified"
    if old is None:
        status = "added"
    elif new is None:
        status = "removed"
    return ChangedFile(
        path=path,
        previous_path=previous_path,
        status=status,
        old_content=old,
        new_content=new,
        patch="".join(unified_diff((old or "").splitlines(True), (new or "").splitlines(True))),
    )


def pull_request(*files: ChangedFile) -> PullRequestData:
    return PullRequestData(
        repository="demo/coderisk",
        number=1,
        title="Synthetic changes",
        base_ref="main",
        head_ref="feature",
        base_sha="b" * 40,
        head_sha="a" * 40,
        files=list(files),
    )


@pytest.mark.parametrize(
    ("source", "rule_ids"),
    [
        ("try:\n    run()\nexcept:\n    pass\n", ["PY-EXCEPT-001"]),
        ("try:\n    run()\nexcept Exception:\n    pass\n", []),
        ("try:\n    run()\nexcept \\\n    :\n    pass\n", ["PY-EXCEPT-001"]),
        ("def f(x=[]):\n    pass\n", ["PY-DEFAULT-001"]),
        ("async def f(*, cache={}):\n    pass\n", ["PY-DEFAULT-001"]),
        ("f = lambda x=set(): x\n", ["PY-DEFAULT-001"]),
        ("def f(x=[i for i in range(1)]):\n    pass\n", ["PY-DEFAULT-001"]),
        ("def f(x={1}, y={i: i for i in range(1)}):\n    pass\n", ["PY-DEFAULT-001"]),
        ("def f(x=(1, 2), y=None):\n    pass\n", []),
        ("def f(x=1):\n    items = []\n    return items\n", []),
        ("def f(x=Factory.list()):\n    pass\n", []),
        ("answer = eval('1 + 2')\n", ["PY-EVAL-001"]),
        ("exec('value = 1')\n", ["PY-EXEC-001"]),
        ("message = 'eval(1)'\n# exec('text')\n", []),
        ("service.eval('1')\nrun = eval\nrun('1')\n", []),
        ("handler = eval\n", []),
        ("eval('1'); eval('2')\n", ["PY-EVAL-001"]),
    ],
)
def test_rules_positive_negative_and_boundary(source, rule_ids):
    pr = pull_request(changed_file(None, source))
    result = PythonCodeAnalyzer().analyze(pr)
    assert result.status == "complete"
    assert not result.diagnostics
    assert result.head_sha == pr.head_sha
    assert [f.rule_id for f in result.findings] == rule_ids
    lines = source.splitlines()
    for finding in result.findings:
        location = finding.location
        assert finding.source == "static"
        assert finding.reason and finding.suggestion
        assert location.path == pr.files[0].path and location.side == "new"
        assert finding.evidence in "\n".join(lines[location.start_line - 1 : location.end_line])


def test_top_level_multiline_rule_can_intersect_changed_argument():
    file = changed_file("answer = eval(\n    '1',\n)\n", "answer = eval(\n    '2',\n)\n")
    result = PythonCodeAnalyzer().analyze(pull_request(file))
    assert result.status == "complete"
    assert result.functions == []
    (finding,) = result.findings
    assert finding.rule_id == "PY-EVAL-001"
    assert (finding.location.start_line, finding.location.end_line) == (1, 3)
    assert finding.evidence == "answer = eval(\n    '2',\n)"


def test_unchanged_rule_inside_changed_function_is_not_reported():
    file = changed_file(
        "def f():\n    a = eval('1')\n    return a\n",
        "def f():\n    a = eval('1')\n    return a + 1\n",
    )
    result = PythonCodeAnalyzer().analyze(pull_request(file))
    assert result.status == "complete"
    assert [(f.qualified_name, f.location.side) for f in result.functions] == [
        ("f", "old"),
        ("f", "new"),
    ]
    assert result.findings == []


def test_bare_handler_body_edit_does_not_match_unchanged_header():
    old = "try:\n    run()\nexcept:\n    note(1)\n"
    result = PythonCodeAnalyzer().analyze(
        pull_request(changed_file(old, old.replace("note(1)", "note(2)")))
    )
    assert result.status == "complete"
    assert not result.findings


def test_removed_function_keeps_old_location_but_not_current_findings():
    file = changed_file("def f():\n    return eval('1')\n", None)
    result = PythonCodeAnalyzer().analyze(pull_request(file))
    assert result.status == "complete"
    assert not result.findings
    (function,) = result.functions
    assert function.location.side == "old"


def test_rename_keeps_side_paths():
    file = changed_file(
        "def f():\n    return 1\n",
        "def f():\n    return eval('1')\n",
        path="src/new.py",
        previous_path="src/old.py",
    )
    result = PythonCodeAnalyzer().analyze(pull_request(file))
    assert result.status == "complete"
    assert [(f.location.side, f.location.path) for f in result.functions] == [
        ("old", "src/old.py"),
        ("new", "src/new.py"),
    ]
    assert result.findings[0].location.path == "src/new.py"


@pytest.mark.parametrize("path", ["README.md", "src/config.json"])
def test_non_python_pr_is_explicitly_not_applicable(path):
    result = PythonCodeAnalyzer().analyze(
        pull_request(ChangedFile(path=path, status="modified", patch=None))
    )
    assert result.status == "complete"
    assert not result.findings
    assert [d.code for d in result.diagnostics] == ["NO_PYTHON_FILES"]


@pytest.mark.parametrize(
    ("update", "code"),
    [
        ({"patch": None}, "PATCH_MISSING"),
        ({"patch": "@@ untrusted header text\n"}, "HUNK_HEADER_INVALID"),
        ({"new_content": None}, "SOURCE_MISSING"),
        ({"new_content": "a different file\n"}, "DIFF_SOURCE_MISMATCH"),
    ],
)
def test_all_unusable_python_input_is_failed(update, code):
    file = changed_file(None, "eval('1')\n").model_copy(update=update)
    result = PythonCodeAnalyzer().analyze(pull_request(file))
    assert result.status == "failed"
    assert not result.functions and not result.findings
    assert code in {d.code for d in result.diagnostics}
    assert all("untrusted header text" not in d.message for d in result.diagnostics)


def test_bad_file_does_not_hide_findings_from_good_file():
    bad = changed_file(None, "def f(:\n    pass\n", path="a.py")
    good = changed_file(None, "eval('1')\n", path="b.py")
    result = PythonCodeAnalyzer().analyze(pull_request(bad, good))
    assert result.status == "partial"
    assert [(d.path, d.code) for d in result.diagnostics] == [("a.py", "PYTHON_SYNTAX_ERROR")]
    assert [f.location.path for f in result.findings] == ["b.py"]


def test_missing_old_and_truncated_patch_keep_verified_head_findings():
    file = changed_file("answer = 1\n", "answer = eval('1')\n").model_copy(
        update={"old_content": None, "patch_truncated": True}
    )
    result = PythonCodeAnalyzer().analyze(pull_request(file))
    assert result.status == "partial"
    assert {d.code for d in result.diagnostics} == {"PATCH_TRUNCATED", "SOURCE_MISSING"}
    assert [f.rule_id for f in result.findings] == ["PY-EVAL-001"]


def test_context_omission_does_not_prevent_static_rule():
    file = changed_file(None, "def f():\n    return eval('1')\n")
    analyzer = PythonCodeAnalyzer(ast_limits=ASTLimits(max_context_chars=8))
    result = analyzer.analyze(pull_request(file))
    assert result.status == "partial"
    assert not result.functions
    assert [d.code for d in result.diagnostics] == ["CONTEXT_LIMIT"]
    assert [f.rule_id for f in result.findings] == ["PY-EVAL-001"]


def test_pr_context_budget_is_applied_across_files():
    source = "def f():\n    return eval('1')\n"
    files = [changed_file(None, source, path=p) for p in ("a.py", "b.py")]
    result = PythonCodeAnalyzer(
        ast_limits=ASTLimits(max_total_context_chars=len(source.rstrip()))
    ).analyze(pull_request(*files))
    assert result.status == "partial"
    assert [f.location.path for f in result.functions] == ["a.py"]
    assert [f.location.path for f in result.findings] == ["a.py", "b.py"]
    assert [d.code for d in result.diagnostics] == ["PR_CONTEXT_LIMIT"]


def test_file_and_finding_budgets_keep_deterministic_subset():
    files = [
        changed_file(None, "eval('1')\nexec('x = 1')\n", path=path)
        for path in ("c.py", "b.py", "a.py")
    ]
    analyzer = PythonCodeAnalyzer(max_python_files=2, max_findings=1)
    result = analyzer.analyze(pull_request(*files))
    assert result.status == "partial"
    assert {d.code for d in result.diagnostics} == {"PYTHON_FILE_LIMIT", "FINDING_LIMIT"}
    assert [(f.location.path, f.rule_id) for f in result.findings] == [("a.py", "PY-EVAL-001")]
    assert result == analyzer.analyze(pull_request(*reversed(files)))


def test_exact_finding_budget_has_no_coverage_loss():
    pr = pull_request(changed_file(None, "eval('1')\n"))
    assert PythonCodeAnalyzer(max_findings=1).analyze(pr).status == "complete"


def test_path_limit_is_reported_instead_of_raising():
    file = changed_file(None, "answer = eval('1')\n", path="a/" * 512 + "x.py")
    result = PythonCodeAnalyzer().analyze(pull_request(file))
    assert result.status == "failed"
    assert [d.code for d in result.diagnostics] == ["SOURCE_PATH_LIMIT"]


def test_shared_fixture_works_through_code_analyzer_and_fake_reviewer():
    path = Path(__file__).parent / "fixtures" / "review_example.json"
    sample = json.loads(path.read_text(encoding="utf-8"))
    pr = PullRequestData.model_validate(sample["pull_request"])
    task = ReviewTask.model_validate(sample["task"])
    analyzer: CodeAnalyzer = PythonCodeAnalyzer()

    result = analyzer.analyze(pr)
    assert result.status == "complete" and result.head_sha == pr.head_sha
    assert AnalysisResult.model_validate_json(result.model_dump_json()) == result
    assert result.model_dump_json() == analyzer.analyze(pr).model_dump_json()
    (finding,) = result.findings
    assert finding.rule_id == "PY-EVAL-001"
    assert finding.location.start_line == 2
    assert "eval(text)" in finding.evidence

    report = asyncio.run(FakeReviewer().review(task.id, pr, result))
    assert report.head_sha == pr.head_sha and report.is_mock
    assert report.findings == result.findings
