import asyncio
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event, get_ident
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from p0_demo import static_review_upstream
from pydantic import ValidationError
from test_webhooks import BASE, HEAD, SECRET, assert_error, make_payload, send

from app.analyzers.analyzer import PythonCodeAnalyzer
from app.core.config import Settings
from app.db.sqlite import SQLiteReviewRepository
from app.main import create_app
from app.schemas.models import (
    AnalysisResult,
    CreateReviewRequest,
    Diagnostic,
    ErrorDetail,
    PullRequestData,
    ReviewReport,
)
from app.services.coordinator import ReviewCoordinator

FIXTURE = Path(__file__).parent / "fixtures" / "review_example.json"
BODY = {"repository": "demo/repo", "pr_number": 12}


class StubGateway:
    def __init__(self, pr):
        self.pr = pr
        self.calls = []

    async def fetch_pull_request(self, repository, number):
        self.calls.append((repository, number))
        await asyncio.sleep(0)
        return self.pr.model_copy(deep=True)


class StubAnalyzer:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def analyze(self, pr):
        self.calls.append((get_ident(), pr))
        return self.result


@pytest.fixture
def services(tmp_path):
    example = json.loads(FIXTURE.read_text("utf-8"))
    pr = PullRequestData.model_validate(
        {
            **example["pull_request"],
            "repository": "demo/repo",
            "number": 12,
            "base_sha": BASE,
            "head_sha": HEAD,
        }
    )
    analysis = AnalysisResult.model_validate({**example["analysis"], "head_sha": HEAD})
    settings = Settings(
        _env_file=None,
        mock_enabled=False,
        review_db=tmp_path / "reviews.sqlite3",
        github_token=None,
        github_webhook_secret=SECRET,
        github_allowed_repositories={"demo/repo"},
        github_webhook_delivery_db=tmp_path / "deliveries.sqlite3",
    )
    return settings, StubGateway(pr), StubAnalyzer(analysis)


def wait_for_report(client, task_id):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        response = client.get(f"/api/v1/tasks/{task_id}/report")
        if response.status_code != 409:
            assert response.status_code == 200
            return ReviewReport.model_validate(response.json())
        time.sleep(0.01)
    pytest.fail("The review report did not become available")


def test_http_admission_pending_query_and_persisted_fake(services):
    settings, gateway, analyzer = services
    started, release = Event(), Event()

    class BlockingAnalyzer:
        def analyze(self, pr):
            started.set()
            assert release.wait(5)
            return analyzer.analyze(pr)

    app = create_app(settings, gateway=gateway, analyzer=BlockingAnalyzer())
    with TestClient(app) as client:
        try:
            assert client.get("/health").json()["mode"] == "real"
            response = client.post("/api/v1/reviews", json=BODY)
            assert response.status_code == 202 and response.headers["x-request-id"]
            task = response.json()
            assert task["status"] == "queued" and task["is_mock"]
            assert task["base_sha"] == BASE and task["head_sha"] == HEAD
            detail = f"/api/v1/tasks/{task['id']}"
            assert started.wait(5)
            assert client.get(detail).json()["status"] == "running"
            assert_error(client.get(f"{detail}/report"), 409, "REPORT_NOT_READY")
            duplicate = client.post("/api/v1/reviews", json={**BODY, "repository": "DEMO/Repo"})
            assert duplicate.status_code == 202 and duplicate.json()["id"] == task["id"]
            assert client.get("/api/v1/tasks?limit=1&offset=1").json() == {
                "items": [],
                "total": 1,
                "limit": 1,
                "offset": 1,
            }
            assert_error(client.get(f"/api/v1/tasks/{uuid4()}/report"), 404, "TASK_NOT_FOUND")
            assert_error(
                client.get("/api/v1/tasks?offset=9223372036854775808"), 422, "VALIDATION_ERROR"
            )
            assert_error(
                client.post("/api/v1/reviews", json={**BODY, "token": "caller-secret"}),
                422,
                "VALIDATION_ERROR",
            )
        finally:
            release.set()
        report = wait_for_report(client, task["id"])
        assert report.status == "completed" and report.is_mock
        assert report.base_sha == BASE and report.head_sha == HEAD
        assert report.findings == analyzer.result.findings
        assert "MOCK_REVIEWER" in {item.code for item in report.diagnostics}
        assert len(analyzer.calls) == 1

    with TestClient(create_app(settings)) as restarted:
        assert restarted.get("/health").json()["mode"] == "unconfigured"
        assert restarted.get(detail).json()["status"] == "completed"
        assert ReviewReport.model_validate(restarted.get(f"{detail}/report").json()) == report
        assert_error(restarted.post("/api/v1/reviews", json=BODY), 503, "NOT_CONFIGURED")


def test_default_a01_and_b03_produce_a_persisted_static_report(services, monkeypatch):
    settings, _, _ = services
    settings.github_token = Settings(_env_file=None, github_token="synthetic-token").github_token
    upstream = static_review_upstream()
    transport = httpx.MockTransport(upstream)
    original_client = httpx.AsyncClient
    clients = []

    def offline_client(**kwargs):
        client = original_client(transport=transport, **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr("app.main.httpx.AsyncClient", offline_client)
    started, release = Event(), Event()
    analyze = PythonCodeAnalyzer.analyze

    def observe_running(analyzer, pr):
        started.set()
        assert release.wait(5)
        return analyze(analyzer, pr)

    monkeypatch.setattr(PythonCodeAnalyzer, "analyze", observe_running)
    with TestClient(create_app(settings)) as client:
        assert client.get("/health").json()["mode"] == "real"
        denied = client.post("/api/v1/reviews", json={"repository": "other/repo", "pr_number": 1})
        assert_error(denied, 403, "REPOSITORY_NOT_ALLOWED")
        assert upstream.requests == []
        try:
            response = client.post(
                "/api/v1/reviews", json={"repository": "demo/repo", "pr_number": 1}
            )
            assert response.status_code == 202
            task = response.json()
            assert task["status"] == "queued" and task["is_mock"] is True
            detail_url = f"/api/v1/tasks/{task['id']}"
            assert started.wait(5)
            assert client.get(detail_url).json()["status"] == "running"
            assert_error(client.get(f"{detail_url}/report"), 409, "REPORT_NOT_READY")
        finally:
            release.set()
        report = wait_for_report(client, task["id"])
        detail = client.get(detail_url).json()
        assert detail["status"] == report.status == "completed"
        assert detail["id"] == str(report.task_id) == task["id"]
        assert detail["base_sha"] == report.base_sha == upstream.metadata["base"]["sha"]
        assert detail["head_sha"] == report.head_sha == upstream.metadata["head"]["sha"]
        assert detail["is_mock"] and report.is_mock
        assert {item.code for item in report.diagnostics} == {"MOCK_REVIEWER"}
        (finding,) = report.findings
        assert (finding.rule_id, finding.source, finding.evidence) == (
            "PY-DEFAULT-001",
            "static",
            "def collect(items=[]):",
        )
        assert finding.location.model_dump() == {
            "path": "src/collector.py",
            "side": "new",
            "start_line": 1,
            "end_line": 1,
        }
        assert client.get("/api/v1/tasks").json()["items"] == [detail]
        assert all(
            req.headers["Authorization"] == "Bearer synthetic-token" for req in upstream.requests
        )
        assert not clients[0].is_closed
    assert len(clients) == 1 and clients[0].is_closed
    settings.github_token = None
    with TestClient(create_app(settings)) as restarted:
        assert restarted.get(detail_url).json() == detail
        assert restarted.get(f"{detail_url}/report").json() == report.model_dump(mode="json")


def test_missing_github_credentials_do_not_create_task(services):
    settings, _, _ = services
    with TestClient(create_app(settings)) as client:
        assert_error(client.post("/api/v1/reviews", json=BODY), 503, "NOT_CONFIGURED")
        assert_error(send(client), 503, "NOT_CONFIGURED")
        assert client.get("/api/v1/tasks").json()["items"] == []


def test_task_store_failure_does_not_return_accepted(services):
    settings, gateway, analyzer = services
    settings.review_db = settings.review_db.parent / "missing-parent" / "reviews.sqlite3"
    with TestClient(create_app(settings, gateway=gateway, analyzer=analyzer)) as client:
        assert_error(
            client.post("/api/v1/reviews", json=BODY),
            503,
            "REVIEW_STORE_UNAVAILABLE",
            retryable=True,
        )
        assert_error(send(client), 503, "REVIEW_STORE_UNAVAILABLE", retryable=True)
    assert analyzer.calls == []


def test_same_database_paths_rejected(tmp_path):
    path = tmp_path / "reviews.sqlite3"
    with pytest.raises(ValidationError, match="different database files"):
        Settings(_env_file=None, review_db=path, github_webhook_delivery_db=path)


@pytest.mark.parametrize("changed", ["base", "head"])
def test_webhook_rejects_mismatched_sha(services, changed):
    settings, gateway, analyzer = services
    with TestClient(create_app(settings, gateway=gateway, analyzer=analyzer)) as client:
        payload = make_payload()
        payload["pull_request"][changed]["sha"] = "c" * 40
        assert_error(send(client, payload), 409, "WEBHOOK_SNAPSHOT_MISMATCH")
        assert client.get("/api/v1/tasks").json()["total"] == 0
        assert send(client).status_code == 202
        task = client.get("/api/v1/tasks").json()["items"][0]
        assert wait_for_report(client, task["id"]).status == "completed"
    assert len(gateway.calls) == 2 and len(analyzer.calls) == 1


def test_webhook_reuses_task_after_delivery_write_failure_and_restart(services):
    settings, gateway, analyzer = services
    with TestClient(create_app(settings, gateway=gateway, analyzer=analyzer)) as client:
        assert send(client, delivery="initial").status_code == 202
        assert send(client, delivery="initial").status_code == 202
        assert len(gateway.calls) == 1
        with closing(sqlite3.connect(settings.github_webhook_delivery_db)) as db:
            db.execute("""
                CREATE TRIGGER fail_delivery BEFORE INSERT ON webhook_deliveries
                BEGIN SELECT RAISE(ABORT, 'write failed'); END
            """)
        gateway.pr.base_sha = "c" * 40
        payload = make_payload(base_sha=gateway.pr.base_sha)
        assert_error(
            send(client, payload), 503, "WEBHOOK_DELIVERY_STORE_UNAVAILABLE", retryable=True
        )
        page = client.get("/api/v1/tasks").json()
        assert page["total"] == 2
        newest, original = page["items"]
        assert newest["head_sha"] == original["head_sha"] == HEAD
        assert (newest["base_sha"], original["base_sha"]) == ("c" * 40, BASE)
        for task in page["items"]:
            assert wait_for_report(client, task["id"]).is_mock
    assert len(gateway.calls) == len(analyzer.calls) == 2

    with closing(sqlite3.connect(settings.github_webhook_delivery_db)) as db:
        db.execute("DROP TRIGGER fail_delivery")
    with TestClient(create_app(settings)) as restarted:
        assert send(restarted, payload).status_code == 202
        assert send(restarted, payload, delivery="different-id").status_code == 202
        assert restarted.get("/api/v1/tasks").json()["total"] == 2
    with closing(sqlite3.connect(settings.github_webhook_delivery_db)) as db:
        rows = dict(db.execute("SELECT delivery_id, task_id FROM webhook_deliveries"))
    assert rows == {
        "initial": original["id"],
        "delivery-1": newest["id"],
        "different-id": newest["id"],
    }


def test_concurrent_manual_and_webhook_admissions_share_one_task(services):
    settings, gateway, analyzer = services
    with (
        TestClient(create_app(settings, gateway=gateway, analyzer=analyzer)) as client,
        ThreadPoolExecutor(max_workers=8) as pool,
    ):
        calls = [pool.submit(send, client, delivery=f"delivery-{i}") for i in range(4)] + [
            pool.submit(client.post, "/api/v1/reviews", json=BODY) for _ in range(4)
        ]
        responses = [call.result(5) for call in calls]
        assert {response.status_code for response in responses} == {202}
        page = client.get("/api/v1/tasks").json()
        assert page["total"] == 1
        task_id = page["items"][0]["id"]
        assert {response.json()["id"] for response in responses[4:]} == {task_id}
        assert wait_for_report(client, task_id).status == "completed"
        assert len(analyzer.calls) == 1


@pytest.mark.parametrize(
    ("case", "status", "code", "called"),
    [
        ("ok", "completed", None, True),
        ("partial", "degraded", None, True),
        ("analysis_failed", "failed", "ANALYSIS_FAILED", False),
        ("analysis_sha", "failed", "ANALYSIS_SHA_MISMATCH", False),
        ("reviewer_timeout", "degraded", "REVIEWER_TIMEOUT", True),
        ("reviewer_raises", "degraded", "REVIEWER_FAILED", True),
        ("reviewer_failed", "degraded", "UPSTREAM_UNAVAILABLE", True),
        ("invalid_schema", "degraded", "REVIEWER_INVALID_RESPONSE", True),
        ("wrong_task", "degraded", "REVIEWER_INVALID_RESPONSE", True),
        ("wrong_base", "degraded", "REVIEWER_INVALID_RESPONSE", True),
        ("wrong_head", "degraded", "REVIEWER_INVALID_RESPONSE", True),
        ("wrong_mode", "degraded", "REVIEWER_INVALID_RESPONSE", True),
    ],
)
def test_coordinator_review_transitions(services, case, status, code, called):
    settings, gateway, analyzer = services
    if case == "analysis_failed":
        analyzer.result.status = "failed"
    if case == "partial":
        analyzer.result.status = "partial"
        analyzer.result.diagnostics = [Diagnostic(code="MISSING_SOURCE", message="Missing source.")]
    if case == "analysis_sha":
        analyzer.result.head_sha = "e" * 40
    reviewer_threads = []

    class StubReviewer:
        async def review(self, task_id, pr, analysis):
            await asyncio.sleep(0)
            reviewer_threads.append(get_ident())
            assert analysis == analyzer.result
            assert pr == gateway.pr
            if case == "reviewer_timeout":
                await asyncio.sleep(5)
            if case == "reviewer_raises":
                raise RuntimeError("unredacted upstream response")
            report = ReviewReport(
                task_id=task_id,
                base_sha=pr.base_sha,
                head_sha=pr.head_sha,
                status="completed",
                summary="Synthetic report",
                findings=analysis.findings,
            )
            changes = {
                "reviewer_failed": {
                    "status": "failed",
                    "error": ErrorDetail(code="UPSTREAM_UNAVAILABLE", message="Unavailable"),
                },
                "invalid_schema": {"status": "degraded"},
                "wrong_task": {"task_id": uuid4()},
                "wrong_base": {"base_sha": "f" * 40},
                "wrong_head": {"head_sha": "f" * 40},
                "wrong_mode": {"is_mock": True},
            }
            return report.model_copy(update=changes.get(case, {}))

    async def verify():
        store = SQLiteReviewRepository(settings.review_db)
        coordinator = ReviewCoordinator(
            gateway,
            analyzer,
            StubReviewer(),
            store,
            reviewer_timeout=0.1 if case == "reviewer_timeout" else 5,
        )
        initial = await coordinator.submit(CreateReviewRequest(**BODY))
        # Races with the scheduled executor and repeats after completion.
        await asyncio.gather(coordinator.run(initial.id), coordinator.run(initial.id))
        await coordinator.run(initial.id)
        final = await store.get_task(initial.id)
        report = await store.get_report(initial.id)
        assert final.status == report.status == status
        assert final.error == report.error
        assert (report.error.code if report.error else None) == code
        assert "unredacted" not in report.model_dump_json()
        assert report.task_id == final.id and report.base_sha == BASE and report.head_sha == HEAD
        assert len(analyzer.calls) == 1 and analyzer.calls[0][0] != get_ident()
        assert reviewer_threads == ([get_ident()] if called else [])
        if status == "degraded":
            assert report.findings == analyzer.result.findings
            assert report.diagnostics
        await coordinator.close()

    asyncio.run(verify())


def test_shutdown_marks_running_task_interrupted_without_reexecution(services):
    settings, gateway, analyzer = services
    entered = Event()

    class PausedReviewer:
        async def review(self, task_id, pr, analysis):
            entered.set()
            await asyncio.sleep(30)

    with TestClient(
        create_app(settings, gateway=gateway, analyzer=analyzer, reviewer=PausedReviewer())
    ) as client:
        task_id = client.post("/api/v1/reviews", json=BODY).json()["id"]
        assert entered.wait(5)
    with TestClient(create_app(settings, gateway=gateway, analyzer=analyzer)) as restarted:
        task = restarted.get(f"/api/v1/tasks/{task_id}").json()
        assert task["status"] == "failed" and task["error"]["code"] == "INTERRUPTED"
        report = restarted.get(f"/api/v1/tasks/{task_id}/report").json()
        assert report["status"] == "failed" and report["error"] == task["error"]
        assert {item["code"] for item in report["diagnostics"]} == {"INTERRUPTED"}
        assert restarted.post("/api/v1/reviews", json=BODY).json()["id"] == task_id
    assert len(analyzer.calls) == 1
