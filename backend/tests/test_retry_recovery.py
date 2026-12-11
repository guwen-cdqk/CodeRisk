import asyncio
import hashlib
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from multiprocessing import get_context
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient
from test_review_publication import (
    COMMENT_PATH,
    NEW_HEAD,
    REPO,
    THREAD_PATH,
    OfflineComments,
    comment,
    queue,
    snapshot,
    stored_publication,
)

from app.core.config import Settings
from app.core.errors import ModuleError
from app.db.sqlite import SQLiteReviewRepository
from app.integrations.github_comments import PublishingGitHubGateway, render_summary
from app.main import create_app
from app.schemas.models import (
    AnalysisResult,
    Diagnostic,
    ErrorDetail,
    RetryTaskRequest,
    ReviewReport,
)
from app.services.coordinator import ReviewCoordinator

AUTH = {"Authorization": "Bearer offline-operator"}


def saved_report(task, status):
    return ReviewReport(
        task_id=task.id,
        base_sha=task.base_sha,
        head_sha=task.head_sha,
        is_mock=task.is_mock,
        status=status,
        summary="离线报告",
        diagnostics=[Diagnostic(code="PARTIAL", message="部分覆盖")]
        if status == "degraded"
        else [],
        error=ErrorDetail(code="FAILED_ANALYSIS", message="分析失败")
        if status == "failed"
        else None,
    )


async def seed(store, status, pr=None):
    task = await queue(store, pr or snapshot())
    if status != "queued":
        await store.claim(task.id)
    if status not in ("queued", "running"):
        await store.finish(saved_report(task, status))
    return task.id


def _die_with_work(database, sender):
    store = SQLiteReviewRepository(database)

    async def prepare():
        return await seed(store, "queued"), await seed(store, "running", snapshot(NEW_HEAD))

    with sender, store.execution_lock():
        sender.send(asyncio.run(prepare()))
        time.sleep(60)


class Analyzer:
    def __init__(self):
        self.calls = []

    def analyze(self, pr):
        self.calls.append(pr)
        return AnalysisResult(head_sha=pr.head_sha, status="complete")


class Reviewer:
    def __init__(self, *, block=False, fail=False):
        self.calls = 0
        self.entered = Event()
        self.release = Event()
        if not block:
            self.release.set()
        self.fail = fail

    async def review(self, task_id, pr, analysis):
        self.calls += 1
        self.entered.set()
        while not self.release.is_set():
            await asyncio.sleep(0.01)
        if self.fail:
            raise RuntimeError("模型原始信息不得泄漏")
        return ReviewReport(
            task_id=task_id,
            base_sha=pr.base_sha,
            head_sha=pr.head_sha,
            status="completed",
            summary="新的离线报告",
        )


@pytest.fixture
def setup(tmp_path):
    database = tmp_path / "reviews.sqlite3"
    settings = Settings(
        _env_file=None,
        mock_enabled=False,
        retry_token="offline-operator",
        review_db=database,
        github_token=None,
        github_webhook_delivery_db=tmp_path / "deliveries.sqlite3",
        github_publish_enabled=False,
    )
    return settings, SQLiteReviewRepository(database), OfflineComments()


@contextmanager
def runtime(settings, upstream, *, analyzer=None, reviewer=None):
    github = httpx.AsyncClient(transport=httpx.MockTransport(upstream.respond))
    gateway = PublishingGitHubGateway(github, allowed_repositories={REPO})
    try:
        with TestClient(
            create_app(
                settings, gateway=gateway, analyzer=analyzer, reviewer=reviewer or Reviewer()
            )
        ) as client:
            yield client
    finally:
        asyncio.run(github.aclose())


def task_url(task_id):
    return f"/api/v1/tasks/{task_id}"


def retry(client, task_id, scope, headers=AUTH):
    return client.post(f"{task_url(task_id)}/retry", json={"scope": scope}, headers=headers)


def wait_task(client, task_id, predicate):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        response = client.get(task_url(task_id))
        assert response.status_code == 200
        task = response.json()
        if predicate(task):
            return task
        time.sleep(0.01)
    pytest.fail("任务状态未完成转换")


def assert_error(response, status, code):
    assert response.status_code == status
    body = response.json()
    assert body["request_id"] == response.headers["x-request-id"]
    assert body["error"]["code"] == code


def test_process_exit_recovers_only_after_live_owner_is_gone(setup):
    settings, store, upstream = setup
    context = get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_die_with_work, args=(store.path, sender))
    with receiver, sender:
        process.start()
        try:
            assert receiver.poll(15)
            queued, running = receiver.recv()
            with runtime(settings, upstream) as second:
                assert second.get(task_url(queued)).json()["status"] == "queued"
                assert second.get(task_url(running)).json()["status"] == "running"
                assert_error(retry(second, running, "review"), 503, "REVIEW_WORKER_ACTIVE")
        finally:
            process.terminate()
            process.join(5)
    assert process.exitcode is not None

    reviewer, analyzer = Reviewer(), Analyzer()
    with runtime(settings, upstream, analyzer=analyzer, reviewer=reviewer) as new:
        for task_id in (queued, running):
            task = new.get(task_url(task_id)).json()
            report = new.get(f"{task_url(task_id)}/report").json()
            assert task["status"] == report["status"] == "failed"
            assert task["error"] == report["error"]
            assert report["error"]["code"] == "INTERRUPTED"
            assert report["diagnostics"][0]["code"] == "INTERRUPTED"
    assert not analyzer.calls and reviewer.calls == 0
    assert upstream.http_calls == []


@pytest.mark.parametrize(
    ("previous", "reviewer_fails", "terminal"),
    [
        ("failed", False, "completed"),
        ("degraded", False, "completed"),
        ("degraded", True, "degraded"),
    ],
)
def test_retry_preserves_attempt_history_and_cannot_be_claimed_twice(
    setup, previous, reviewer_fails, terminal
):
    settings, store, upstream = setup
    task_id = asyncio.run(seed(store, previous))
    analyzer, reviewer = Analyzer(), Reviewer(block=True, fail=reviewer_fails)
    base = task_url(task_id)
    with runtime(settings, upstream, analyzer=analyzer, reviewer=reviewer) as client:
        old = client.get(f"{base}/report").json()
        try:
            with ThreadPoolExecutor(max_workers=2) as callers:
                results = list(callers.map(lambda _: retry(client, task_id, "review"), range(2)))
            assert sorted(response.status_code for response in results) == [202, 409]
            accepted = next(response.json() for response in results if response.status_code == 202)
            assert (accepted["id"], accepted["status"], accepted["attempt"]) == (
                str(task_id),
                "queued",
                2,
            )
            assert reviewer.entered.wait(5)
            assert_error(client.get(f"{base}/report"), 409, "REPORT_NOT_READY")
            assert client.get(f"{base}/report?attempt=1").json() == old
            assert_error(retry(client, task_id, "review"), 409, "RETRY_CONFLICT")
        finally:
            reviewer.release.set()
        latest = wait_task(client, task_id, lambda task: task["status"] == terminal)
        assert latest["attempt"] == 2
        assert client.get(f"{base}/report").json()["status"] == terminal
        assert client.get(f"{base}/report?attempt=1").json() == old
        assert_error(client.get(f"{base}/report?attempt=3"), 404, "ATTEMPT_NOT_FOUND")
    assert reviewer.calls == len(analyzer.calls) == 1
    assert analyzer.calls[0].head_sha == accepted["head_sha"]
    assert upstream.writes == []


def test_retry_authentication_errors_and_stale_snapshot(setup):
    settings, store, upstream = setup
    task_id = asyncio.run(seed(store, "failed"))
    with runtime(settings, upstream) as client:
        assert_error(retry(client, task_id, "review", {}), 401, "RETRY_UNAUTHORIZED")
        assert_error(
            client.post(f"{task_url(task_id)}/retry", json={"scope": "all"}, headers=AUTH),
            422,
            "VALIDATION_ERROR",
        )
        upstream.metadata["head"]["sha"] = NEW_HEAD
        assert_error(retry(client, task_id, "review"), 409, "STALE_SNAPSHOT")
        assert client.get(task_url(task_id)).json()["attempt"] == 1
        assert_error(
            retry(client, "00000000-0000-4000-8000-000000000001", "review"), 404, "TASK_NOT_FOUND"
        )
    settings.retry_token = None
    with runtime(settings, upstream) as client:
        assert_error(retry(client, task_id, "review"), 503, "RETRY_NOT_CONFIGURED")
    assert upstream.writes == []


def test_archive_and_queued_state_rollback_together(setup):
    settings, store, upstream = setup
    task_id = asyncio.run(seed(store, "degraded"))
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("""
            CREATE TRIGGER reject_retry BEFORE UPDATE OF report_json ON review_tasks
            WHEN NEW.status = 'queued'
            BEGIN SELECT RAISE(ABORT, '模拟重试事务失败'); END
        """)
    with runtime(settings, upstream) as client:
        old = client.get(f"{task_url(task_id)}/report").json()
        assert_error(retry(client, task_id, "review"), 503, "REVIEW_STORE_UNAVAILABLE")
        task = client.get(task_url(task_id)).json()
        assert task["attempt"] == 1 and task["status"] == "degraded"
        assert client.get(f"{task_url(task_id)}/report").json() == old
        assert_error(client.get(f"{task_url(task_id)}/report?attempt=2"), 404, "ATTEMPT_NOT_FOUND")


async def seed_publication(store, *, pending, with_digest=False):
    pr = snapshot()
    task_id = await seed(store, "degraded", pr)
    report = await store.get_report(task_id)
    assert await store.claim_publication(task_id) == "claimed"
    body = render_summary(pr, report)
    if with_digest:
        digest = hashlib.sha256(body.encode()).hexdigest()
        assert await store.reserve_comment_write(task_id, None, digest)
    if not pending:
        await store.finish_publication(task_id, "failed", error_code="GITHUB_FORBIDDEN")
    return task_id, body


@pytest.mark.parametrize("observed", [True, False])
@pytest.mark.parametrize("advanced", [True, False])
def test_interrupted_intent_is_reconciled_read_only(setup, observed, advanced):
    settings, store, upstream = setup
    settings.github_publish_enabled = True
    task_id, body = asyncio.run(seed_publication(store, pending=True, with_digest=True))
    if observed:
        upstream.comments.append(comment(99, body))
    analyzer, reviewer = Analyzer(), Reviewer()
    with runtime(settings, upstream, analyzer=analyzer, reviewer=reviewer) as client:
        recovered = client.get(task_url(task_id)).json()
        assert recovered["publication_status"] == "failed"
        assert recovered["publication_error_code"] == "GITHUB_PUBLICATION_UNCERTAIN"
        assert stored_publication(store.path, task_id)["active"] == 0
        before = client.get(f"{task_url(task_id)}/report").json()
        assert_error(retry(client, task_id, "review"), 409, "PUBLICATION_RECONCILIATION_REQUIRED")
        if advanced:
            upstream.metadata["head"]["sha"] = NEW_HEAD
        response = retry(client, task_id, "publication")
        assert response.status_code == 202 and response.json()["publication_status"] == "pending"
        final = wait_task(client, task_id, lambda task: task["publication_status"] != "pending")
        assert final["publication_status"] == ("published" if observed else "failed")
        assert final["status"] == "degraded"
        assert client.get(f"{task_url(task_id)}/report").json() == before
        if observed:
            assert_error(retry(client, task_id, "publication"), 409, "RETRY_CONFLICT")
    publication = stored_publication(store.path, task_id)
    assert bool(publication["write_digest"]) == (not observed)
    assert upstream.writes == []
    assert not analyzer.calls and reviewer.calls == 0


@pytest.mark.parametrize("response_code", [None, 403, 429])
def test_publication_retry_reuses_result_and_handles_remote_failures(setup, response_code):
    settings, store, upstream = setup
    settings.github_publish_enabled = True
    task_id, _ = asyncio.run(seed_publication(store, pending=True))
    called, release = Event(), Event()

    async def outcome(request, body):
        called.set()
        while not release.is_set():
            await asyncio.sleep(0.01)
        if response_code is not None:
            return httpx.Response(response_code, json={"message": "不得泄漏远端正文"})
        return None

    upstream.before_write = outcome
    analyzer, reviewer = Analyzer(), Reviewer()
    with runtime(settings, upstream, analyzer=analyzer, reviewer=reviewer) as client:
        task = client.get(task_url(task_id)).json()
        assert task["publication_error_code"] == "PUBLICATION_INTERRUPTED"
        report = client.get(f"{task_url(task_id)}/report").json()
        try:
            response = retry(client, task_id, "publication")
            assert response.status_code == 202
            assert response.json()["publication_status"] == "pending"
            assert called.wait(5)
            assert_error(retry(client, task_id, "publication"), 409, "RETRY_CONFLICT")
        finally:
            release.set()
        latest = wait_task(client, task_id, lambda task: task["publication_status"] != "pending")
        assert latest["status"] == "degraded"
        expected_code = {None: None, 403: "GITHUB_FORBIDDEN", 429: "GITHUB_RATE_LIMITED"}
        assert latest["publication_error_code"] == expected_code[response_code]
        assert latest["publication_status"] == ("published" if response_code is None else "failed")
        assert client.get(f"{task_url(task_id)}/report").json() == report
        assert "不得泄漏" not in str(latest)
    assert upstream.writes == [("POST", THREAD_PATH)]
    assert not analyzer.calls and reviewer.calls == 0


def test_publication_retry_cannot_overwrite_newer_comment(setup):
    settings, store, upstream = setup
    settings.github_publish_enabled = True
    task_id, old_body = asyncio.run(seed_publication(store, pending=False))
    prior = asyncio.run(store.get_report(task_id))
    newer = prior.model_copy(update={"generated_at": prior.generated_at.replace(year=2098)})
    upstream.comments.append(comment(99, render_summary(snapshot(), newer)))
    assert upstream.comments[0]["body"] != old_body
    with runtime(settings, upstream) as client:
        assert retry(client, task_id, "publication").status_code == 202
        task = wait_task(client, task_id, lambda task: task["publication_status"] != "pending")
        assert task["publication_status"] == "not_requested"
        assert task["publication_error_code"] == "STALE_REPORT"
    assert upstream.writes == []


def test_native_cancellation_cannot_strand_a_committed_retry(setup):
    _, store, _ = setup

    class Verifier:
        async def check_current_snapshot(self, pr):
            pass

    async def verify():
        task_id = await seed(store, "failed")
        committed, release = asyncio.Event(), asyncio.Event()
        durable_retry = store.retry_review

        async def pause_after_commit(task_id, expected_attempt):
            result = await durable_retry(task_id, expected_attempt)
            committed.set()
            await release.wait()
            return result

        store.retry_review = pause_after_commit
        reviewer, analyzer = Reviewer(), Analyzer()
        coordinator = ReviewCoordinator(
            None, analyzer, reviewer, store, snapshot_verifier=Verifier()
        )
        request = asyncio.create_task(coordinator.retry(task_id, RetryTaskRequest(scope="review")))
        try:
            await asyncio.wait_for(committed.wait(), 5)
            request.cancel()
            await asyncio.sleep(0)
            request.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await request
            async with asyncio.timeout(5):
                while (await store.get_task(task_id)).status != "completed":
                    await asyncio.sleep(0.01)
        finally:
            release.set()
            await coordinator.close()
        assert reviewer.calls == len(analyzer.calls) == 1
        assert (await store.get_attempt_report(task_id, 1)).status == "failed"

    asyncio.run(verify())


def test_review_worker_rechecks_snapshot_after_admission(setup):
    _, store, _ = setup

    class Verifier:
        async def check_current_snapshot(self, pr):
            if self.checked:
                raise ModuleError("STALE_SNAPSHOT", "PR snapshot changed", status_code=409)
            self.checked = True

        checked = False

    async def verify():
        task_id = await seed(store, "failed")
        reviewer, analyzer = Reviewer(), Analyzer()
        coordinator = ReviewCoordinator(
            None, analyzer, reviewer, store, snapshot_verifier=Verifier()
        )
        try:
            task = await coordinator.retry(task_id, RetryTaskRequest(scope="review"))
            assert task.status == "queued"
            async with asyncio.timeout(5):
                while (await store.get_task(task_id)).status != "failed":
                    await asyncio.sleep(0.01)
        finally:
            await coordinator.close()
        assert (await store.get_report(task_id)).error.code == "STALE_SNAPSHOT"
        assert not analyzer.calls and reviewer.calls == 0

    asyncio.run(verify())


def test_publication_retry_can_settle_a_different_attempts_intent(setup):
    settings, store, upstream = setup
    settings.github_publish_enabled = True

    async def prepare():
        old_id, old_body = await seed_publication(store, pending=True, with_digest=True)
        await store.finish_publication(old_id, "failed", error_code="GITHUB_PUBLICATION_UNCERTAIN")
        new_id = await seed(store, "completed", snapshot(NEW_HEAD))
        assert await store.claim_publication(new_id) == "claimed"
        await store.finish_publication(new_id, "failed", error_code="GITHUB_PUBLICATION_UNCERTAIN")
        return old_id, old_body, new_id

    old_id, old_body, new_id = asyncio.run(prepare())
    upstream.metadata["head"]["sha"] = NEW_HEAD
    upstream.comments.append(comment(99, old_body))
    with runtime(settings, upstream) as client:
        response = retry(client, new_id, "publication")
        assert response.status_code == 202
        ready = wait_task(client, new_id, lambda task: task["publication_status"] != "pending")
        assert ready["publication_error_code"] == "PUBLICATION_PREVIOUS_CONFIRMED"
        assert client.get(task_url(old_id)).json()["publication_status"] == "published"
        assert upstream.writes == []
        assert retry(client, new_id, "publication").status_code == 202
        final = wait_task(client, new_id, lambda task: task["publication_status"] != "pending")
        assert final["publication_status"] == "published"
    assert len(upstream.comments) == 1
    assert upstream.writes == [("PATCH", f"{COMMENT_PATH}99")]


def test_failure_without_write_reservation_can_be_retried(setup):
    settings, store, upstream = setup
    settings.github_publish_enabled = True
    task_id = asyncio.run(seed(store, "completed"))
    assert asyncio.run(store.claim_publication(task_id)) == "claimed"
    asyncio.run(
        store.finish_publication(task_id, "failed", error_code="GITHUB_PUBLICATION_UNCERTAIN")
    )
    with runtime(settings, upstream) as client:
        before = client.get(task_url(task_id)).json()
        assert before["publication_error_code"] == "PUBLICATION_NOT_SENT"
        assert retry(client, task_id, "publication").status_code == 202
        final = wait_task(client, task_id, lambda task: task["publication_status"] != "pending")
        assert final["publication_status"] == "published"
    assert upstream.writes == [("POST", THREAD_PATH)]


def test_failed_startup_recovery_does_not_keep_execution_lock(setup):
    settings, store, upstream = setup
    task_id = asyncio.run(seed(store, "queued"))
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("""
            CREATE TRIGGER reject_recovery BEFORE UPDATE OF report_json ON review_tasks
            BEGIN SELECT RAISE(ABORT, '模拟恢复故障'); END
        """)
    with runtime(settings, upstream) as first:
        assert_error(retry(first, task_id, "review"), 503, "REVIEW_STORE_UNAVAILABLE")
        with closing(sqlite3.connect(store.path)) as db:
            db.execute("DROP TRIGGER reject_recovery")
        with runtime(settings, upstream) as second:
            task = second.get(task_url(task_id)).json()
            assert task["status"] == "failed" and task["error"]["code"] == "INTERRUPTED"
