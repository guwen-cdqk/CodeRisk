from difflib import unified_diff

import pytest

from app.analyzers.analyzer import PythonCodeAnalyzer
from app.reviewers.evidence import check_review
from app.reviewers.provider import ReviewDraft
from app.schemas.models import ChangedFile, PullRequestData


def inputs(source):
    pr = PullRequestData(
        repository="synthetic/coderisk",
        number=1,
        title="Synthetic",
        base_ref="main",
        head_ref="test",
        base_sha="b" * 40,
        head_sha="a" * 40,
        files=[
            ChangedFile(
                path="sample.py",
                status="added",
                new_content=source,
                patch="".join(unified_diff([], source.splitlines(True))),
            )
        ],
    )
    analysis = PythonCodeAnalyzer().analyze(pr)
    data = analysis.findings[0].model_dump(exclude={"source", "rule_id"})
    data["location"].update(start_line=1, end_line=len(source.splitlines()))
    data["evidence"] = source.rstrip()
    return pr, analysis, ReviewDraft(summary="Candidate", findings=[data])


@pytest.mark.parametrize(
    "source",
    [
        "def parse(text):\n    return eval(text)\n",
        "def collect(items=[]):\n    return items\n",
        "try:\n    run()\nexcept:\n    pass\n",
    ],
)
def test_whole_scope_quote_keeps_original_static_finding(source):
    pr, analysis, draft = inputs(source)
    original = analysis.model_dump()
    result = check_review(pr, analysis, draft)
    assert result.findings == tuple(analysis.findings) and not result.incomplete
    assert "DUPLICATE_FINDING_MERGED" in {d.code for d in result.diagnostics}
    assert analysis.model_dump() == original


@pytest.mark.parametrize("case", ["category", "unknown_rule", "two_anchors", "invalid_evidence"])
def test_uncertain_or_invalid_candidates_are_not_silently_folded(case):
    source = "def parse(text):\n    return eval(text)\n"
    if case == "two_anchors":
        source = "def parse(text):\n    a = eval(text)\n    return exec(text)\n"
    pr, analysis, draft = inputs(source)
    if case == "category":
        draft.findings[0].category = "different_risk"
    elif case == "unknown_rule":
        analysis.findings[0].rule_id = "UNKNOWN"
    elif case == "invalid_evidence":
        draft.findings[0].evidence = "invented"
    result = check_review(pr, analysis, draft)
    if case == "invalid_evidence":
        assert result.incomplete and result.findings == tuple(analysis.findings)
        assert "AI_FINDING_REJECTED" in {d.code for d in result.diagnostics}
    else:
        assert [f.source for f in result.findings] == [*["static"] * len(analysis.findings), "ai"]
    assert "DUPLICATE_FINDING_MERGED" not in {d.code for d in result.diagnostics}
