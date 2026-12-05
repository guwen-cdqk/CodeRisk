import asyncio
import json
import time
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.errors import ModuleError
from app.main import create_app
from app.reviewers.ai_reviewer import AIReviewer
from app.reviewers.provider import ModelReply, ReviewDraft, ReviewerSettings
from app.schemas.models import AnalysisResult, PullRequestData, ReviewReport
from app.services.contracts import AIReviewer as ReviewerPort


@pytest.fixture
def inputs():
    sample = json.loads((Path(__file__).parent / "fixtures/review_example.json").read_text("utf-8"))
    return (
        PullRequestData.model_validate(sample["pull_request"]),
        AnalysisResult.model_validate(sample["analysis"]),
    )


class OfflineProvider:
    def __init__(self, analysis, *, error=None, delay=0):
        self.draft = ReviewDraft(
            summary="PRIVATE_MODEL_SUMMARY: entirely safe",
            findings=[item.model_dump(exclude={"source", "rule_id"}) for item in analysis.findings],
        )
        self.calls = 0
        self.error = error
        self.delay = delay

    async def generate(self, request):
        self.calls += 1
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return ModelReply(self.draft, "offline-test", request.prompt_version, None)


def reviewer(provider, **settings):
    return AIReviewer(provider, ReviewerSettings(_env_file=None, **settings))


def test_report_implements_shared_port_and_preserves_snapshot(inputs):
    pr, analysis = inputs
    provider = OfflineProvider(analysis)
    engine: ReviewerPort = reviewer(provider)
    task_id = uuid4()
    before = (pr.model_dump(), analysis.model_dump())
    report = asyncio.run(engine.review(task_id, pr, analysis))
    assert report.task_id == task_id and report.base_sha == pr.base_sha
    assert report.head_sha == pr.head_sha and report.status == "completed"
    assert report.findings == analysis.findings and not report.is_mock
    assert provider.calls == 1 and report.error is None
    assert "PRIVATE_MODEL_SUMMARY" not in report.model_dump_json()
    assert ReviewReport.model_validate_json(report.model_dump_json()) == report
    report.findings[0].suggestion = "mutated by consumer"
    assert (pr.model_dump(), analysis.model_dump()) == before


@pytest.mark.parametrize("case", ["partial", "bad_location", "invalid_copy", "wrong_type"])
def test_incomplete_or_invalid_draft_never_becomes_complete(inputs, case):
    pr, analysis = inputs
    provider = OfflineProvider(analysis)
    if case == "partial":
        analysis.status = "partial"  # Even without upstream diagnostics.
    elif case == "bad_location":
        provider.draft.findings[0].location.start_line = 999
        provider.draft.findings[0].location.end_line = 999
    elif case == "invalid_copy":
        provider.draft.findings[0].severity = "invalid-severity"
    else:
        provider.draft = "not a draft"
    report = asyncio.run(reviewer(provider).review(uuid4(), pr, analysis))
    assert report.status == "degraded" and report.diagnostics
    assert report.findings == analysis.findings
    if case == "partial":
        assert "ANALYSIS_PARTIAL" in {d.code for d in report.diagnostics}
    if case in ("invalid_copy", "wrong_type"):
        assert report.error.code == "LLM_INVALID_RESPONSE"


@pytest.mark.parametrize(
    "failure",
    [
        ModuleError("LLM_RATE_LIMITED", "PRIVATE_KEY", retryable=True),
        RuntimeError("PRIVATE_KEY"),
        ModuleError("PRIVATE_KEY", "PRIVATE_KEY"),
    ],
)
def test_failure_preserves_verified_static_data_and_sanitizes_error(inputs, failure):
    pr, analysis = inputs
    report = asyncio.run(
        reviewer(OfflineProvider(analysis, error=failure)).review(uuid4(), pr, analysis)
    )
    assert report.status == "degraded" and report.findings == analysis.findings
    assert "PRIVATE_KEY" not in report.model_dump_json()
    assert report.error.retryable == (getattr(failure, "code", None) == "LLM_RATE_LIMITED")


def test_deadline_and_cancellation(inputs):
    pr, analysis = inputs
    provider = OfflineProvider(analysis, delay=1)
    report = asyncio.run(reviewer(provider, timeout_seconds=0.01).review(uuid4(), pr, analysis))
    assert report.status == "degraded" and report.error.code == "LLM_TIMEOUT"

    async def cancel():
        task = asyncio.create_task(reviewer(provider).review(uuid4(), pr, analysis))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel())


@pytest.mark.parametrize("case", ["sha", "failed"])
def test_preflight_failure_never_calls_model(inputs, case):
    pr, analysis = inputs
    provider = OfflineProvider(analysis)
    if case == "sha":
        analysis.head_sha = "c" * 40
    else:
        analysis.status = "failed"
    with pytest.raises(ModuleError):
        asyncio.run(reviewer(provider).review(uuid4(), pr, analysis))
    assert provider.calls == 0


def test_input_budget_failure_skips_model_and_keeps_static_data(inputs):
    pr, analysis = inputs
    provider = OfflineProvider(analysis)
    report = asyncio.run(reviewer(provider, max_input_chars=1000).review(uuid4(), pr, analysis))
    assert provider.calls == 0
    assert report.status == "degraded" and report.findings == analysis.findings
    assert report.error.code == "REVIEW_INPUT_TOO_LARGE"


def test_empty_findings_are_not_a_safety_claim(inputs):
    pr, analysis = inputs
    analysis.findings.clear()
    report = asyncio.run(reviewer(OfflineProvider(analysis)).review(uuid4(), pr, analysis))
    assert report.status == "completed" and not report.findings
    assert "不代表代码正确或安全" in report.summary


@pytest.mark.parametrize(
    "case,expected",
    [
        ("complete", "completed"),
        ("partial", "degraded"),
        ("model_error", "degraded"),
        ("bad_evidence", "degraded"),
        ("analysis_failed", "failed"),
    ],
)
def test_a03_admission_reviewer_atomic_persistence_and_queries(inputs, tmp_path, case, expected):
    pr, analysis = inputs
    provider = OfflineProvider(analysis)
    if case == "partial":
        analysis.status = "partial"
    if case == "analysis_failed":
        analysis.status = "failed"
    if case == "model_error":
        provider.error = TimeoutError("PRIVATE_REMOTE_ERROR")
    if case == "bad_evidence":
        provider.draft.findings[0].evidence = "fictional evidence"

    class SnapshotSource:
        async def fetch_pull_request(self, repository, number):
            return pr.model_copy(deep=True)

    class FixtureAnalyzer:
        def analyze(self, snapshot):
            return analysis.model_copy(deep=True)

    settings = Settings(
        _env_file=None,
        mock_enabled=False,
        github_token=None,
        review_db=tmp_path / "reviews.sqlite3",
        github_webhook_delivery_db=tmp_path / "deliveries.sqlite3",
    )
    with TestClient(
        create_app(
            settings,
            gateway=SnapshotSource(),
            analyzer=FixtureAnalyzer(),
            reviewer=reviewer(provider),
        )
    ) as client:
        response = client.post(
            "/api/v1/reviews", json={"repository": pr.repository, "pr_number": pr.number}
        )
        assert response.status_code == 202
        task_id = response.json()["id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            response = client.get(f"/api/v1/tasks/{task_id}/report")
            if response.status_code == 200:
                break
            assert response.status_code == 409
            time.sleep(0.01)
        assert response.status_code == 200
        report = ReviewReport.model_validate(response.json())
        task = client.get(f"/api/v1/tasks/{task_id}").json()
        assert task["status"] == report.status == expected
        assert task["base_sha"] == report.base_sha == pr.base_sha
        assert task["head_sha"] == report.head_sha == pr.head_sha
        assert task["error"] == (report.error.model_dump() if report.error else None)
        assert task["is_mock"] is False and report.is_mock is False
        if case != "analysis_failed":
            assert report.findings == analysis.findings
        assert provider.calls == (0 if case == "analysis_failed" else 1)
    # A restarted application can query persisted results even without model credentials.
    with TestClient(create_app(settings)) as restarted:
        saved = restarted.get(f"/api/v1/tasks/{task_id}/report")
        assert saved.status_code == 200 and saved.json() == report.model_dump(mode="json")
