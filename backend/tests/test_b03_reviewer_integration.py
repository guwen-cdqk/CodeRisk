"""Real B analysis + C evidence gate + A admission/storage, with offline HTTP only."""

import asyncio
import time
from contextlib import ExitStack
from difflib import unified_diff

import httpx
import pytest
from fastapi.testclient import TestClient

from app.analyzers.analyzer import PythonCodeAnalyzer
from app.core.config import Settings
from app.main import create_app
from app.reviewers.ai_reviewer import AIReviewer
from app.reviewers.deepseek import DeepSeekProvider
from app.reviewers.evidence import check_review
from app.reviewers.provider import QwenSettings, ReviewDraft, ReviewerSettings
from app.reviewers.qwen import QwenProvider
from app.schemas.models import ChangedFile, PullRequestData, ReviewReport


def snapshot(source, *, missing_old=False):
    old = "answer = 1\n" if missing_old else ""
    return PullRequestData(
        repository="demo/coderisk",
        number=1,
        title="Offline integration",
        base_ref="main",
        head_ref="feature",
        base_sha="b" * 40,
        head_sha="a" * 40,
        files=[
            ChangedFile(
                path="src/example.py",
                status="modified" if missing_old else "added",
                old_content=None if missing_old else old,
                new_content=source,
                patch="".join(unified_diff(old.splitlines(True), source.splitlines(True))),
            )
        ],
    )


MULTILINE = "answer = eval(\n    '1'\n    '+2'\n    '+3'\n)\n"


@pytest.mark.parametrize(
    "source",
    [
        MULTILINE,
        "answer = eval('" + "x" * 450 + "')\n",
        "answer = eval(\n" + "    '1'\n" * 55 + ")\n",
    ],
)
def test_bounded_b_excerpt_is_kept_but_same_incomplete_ai_quote_is_rejected(source):
    pr = snapshot(source)
    analysis = PythonCodeAnalyzer().analyze(pr)
    assert analysis.status == "complete" and len(analysis.findings) == 1
    finding = analysis.findings[0]
    actual = "\n".join(
        source.splitlines()[finding.location.start_line - 1 : finding.location.end_line]
    )
    assert finding.evidence != actual and finding.evidence in actual
    checked = check_review(pr, analysis, ReviewDraft(summary="Offline candidate", findings=[]))
    assert checked.findings == tuple(analysis.findings) and not checked.incomplete
    draft = ReviewDraft(
        summary="Offline candidate",
        findings=[finding.model_dump(exclude={"source", "rule_id"})],
    )
    checked = check_review(pr, analysis, draft)
    assert checked.findings == tuple(analysis.findings) and checked.incomplete
    assert "AI_FINDING_REJECTED" in {d.code for d in checked.diagnostics}


def test_static_excerpt_must_still_exist_in_its_claimed_range():
    pr = snapshot(MULTILINE)
    analysis = PythonCodeAnalyzer().analyze(pr)
    analysis.findings[0].evidence = "invented evidence"
    checked = check_review(pr, analysis, ReviewDraft(summary="Offline candidate", findings=[]))
    assert not checked.findings and checked.incomplete
    assert "STATIC_FINDING_REJECTED" in {d.code for d in checked.diagnostics}


@pytest.mark.parametrize("vendor", ["deepseek", "qwen"])
@pytest.mark.parametrize("case", ["complete", "missing_old", "model_error", "bad_ai_evidence"])
def test_a_b_c_http_to_saved_report(tmp_path, vendor, case):
    pr = snapshot(MULTILINE, missing_old=case == "missing_old")
    analysis = PythonCodeAnalyzer().analyze(pr)
    calls = []

    def model_http(request):
        calls.append(request.url)
        if case == "model_error":
            return httpx.Response(429, json={"error": "PRIVATE_REMOTE_BODY"})
        draft = ReviewDraft(summary="PRIVATE_UNVERIFIED_SUMMARY", findings=[])
        if case == "bad_ai_evidence":
            draft = ReviewDraft(
                summary="Offline candidate",
                findings=[analysis.findings[0].model_dump(exclude={"source", "rule_id"})],
            )
            draft.findings[0].evidence = "fictional evidence"
        return httpx.Response(
            200,
            json={
                "model": "offline-model",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": draft.model_dump_json()},
                    }
                ],
            },
        )

    class SnapshotSource:
        async def fetch_pull_request(self, repository, number):
            return pr.model_copy(deep=True)

    settings = Settings(
        _env_file=None,
        mock_enabled=False,
        github_token=None,
        review_db=tmp_path / "reviews.sqlite3",
        github_webhook_delivery_db=tmp_path / "deliveries.sqlite3",
    )
    model_settings = (ReviewerSettings if vendor == "deepseek" else QwenSettings)(
        _env_file=None, enabled=True, api_key="offline-test-key"
    )
    provider_type = DeepSeekProvider if vendor == "deepseek" else QwenProvider
    model_client = httpx.AsyncClient(transport=httpx.MockTransport(model_http))
    # TestClient owns a different event loop; MockTransport uses no live network pool.
    with (
        ExitStack() as cleanup,
        TestClient(
            create_app(
                settings,
                gateway=SnapshotSource(),
                analyzer=PythonCodeAnalyzer(),
                reviewer=AIReviewer(
                    provider_type(model_client, model_settings),
                    model_settings,
                ),
            )
        ) as client,
    ):
        cleanup.callback(lambda: asyncio.run(model_client.aclose()))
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
        expected = "completed" if case == "complete" else "degraded"
        assert report.status == expected
        assert report.findings == analysis.findings
        if case == "model_error":
            assert report.error.code == "LLM_RATE_LIMITED" and report.error.retryable
        else:
            assert report.error is None
        codes = {d.code for d in report.diagnostics}
        if case == "missing_old":
            assert {"SOURCE_MISSING", "ANALYSIS_PARTIAL"} <= codes
        if case == "bad_ai_evidence":
            assert "AI_FINDING_REJECTED" in codes
        assert len(calls) == 1 and not report.is_mock
        assert report.base_sha == pr.base_sha and report.head_sha == pr.head_sha
        assert "PRIVATE_" not in report.model_dump_json()
        task = client.get(f"/api/v1/tasks/{task_id}").json()
        assert task["status"] == report.status
        repeated = client.post(
            "/api/v1/reviews", json={"repository": pr.repository, "pr_number": pr.number}
        )
        assert repeated.status_code == 202 and repeated.json()["id"] == task_id
        assert len(calls) == 1
    with TestClient(create_app(settings)) as restarted:
        saved = restarted.get(f"/api/v1/tasks/{task_id}/report")
        assert saved.status_code == 200 and saved.json() == report.model_dump(mode="json")
