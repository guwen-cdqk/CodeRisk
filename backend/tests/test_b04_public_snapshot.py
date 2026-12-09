"""Replay a public GitHub patch with source text pinned to its Git commits."""

import json
import re
from pathlib import Path

import pytest

from app.analyzers.analyzer import PythonCodeAnalyzer
from app.schemas.models import PullRequestData

SNAPSHOT = Path(__file__).parent / "fixtures" / "b04_p0_review_snapshot.json"


@pytest.fixture
def snapshot() -> PullRequestData:
    return PullRequestData.model_validate(json.loads(SNAPSHOT.read_text(encoding="utf-8")))


def locations(result):
    return [
        (f.qualified_name, f.location.side, f.location.path, f.location.start_line)
        for f in result.functions
    ]


def test_public_snapshot_preserves_real_hunks(snapshot):
    file = snapshot.files[0]
    assert len(re.findall(r"^@@ ", file.patch, flags=re.MULTILINE)) == 2
    result = PythonCodeAnalyzer().analyze(snapshot)

    assert result.head_sha == snapshot.head_sha
    assert result.status == "complete" and not result.diagnostics
    assert not result.findings
    path = "backend/app/main.py"
    assert locations(result) == [
        ("create_app.lifespan", "old", path, 39),
        ("create_app.lifespan", "new", path, 40),
    ]
    assert "code_analyzer = analyzer if analyzer is not None else PythonCodeAnalyzer()" in (
        result.functions[1].context
    )
    assert result == PythonCodeAnalyzer().analyze(snapshot)


def test_crlf_transport_preserves_public_snapshot(snapshot):
    analyzer = PythonCodeAnalyzer()
    expected = analyzer.analyze(snapshot)
    file = snapshot.files[0]
    for field in ("old_content", "new_content", "patch"):
        setattr(file, field, getattr(file, field).replace("\n", "\r\n"))

    assert analyzer.analyze(snapshot) == expected


def test_truncated_last_hunk_reports_incomplete_analysis(snapshot):
    file = snapshot.files[0]
    # Simulate a transport cut after the first real edit in the second hunk.
    cutoff = file.patch.index("\n             review_engine =")
    file.patch = file.patch[:cutoff]
    file.patch_truncated = True

    result = PythonCodeAnalyzer().analyze(snapshot)

    assert result.status == "partial"
    assert {d.code for d in result.diagnostics} == {"PATCH_TRUNCATED", "HUNK_COUNT_MISMATCH"}
    assert locations(result) == [("create_app.lifespan", "new", "backend/app/main.py", 40)]
    assert not result.findings


def test_missing_old_source_keeps_real_new_scope(snapshot):
    snapshot.files[0].old_content = None

    result = PythonCodeAnalyzer().analyze(snapshot)

    assert result.status == "partial"
    assert {d.code for d in result.diagnostics} == {"SOURCE_MISSING"}
    assert locations(result) == [("create_app.lifespan", "new", "backend/app/main.py", 40)]


def test_stale_new_snapshot_rejects_new_side_without_losing_old_scope(snapshot):
    file = snapshot.files[0]
    file.new_content = file.old_content

    result = PythonCodeAnalyzer().analyze(snapshot)

    assert result.status == "partial"
    assert {d.code for d in result.diagnostics} == {"DIFF_SOURCE_MISMATCH"}
    assert locations(result) == [("create_app.lifespan", "old", "backend/app/main.py", 39)]
