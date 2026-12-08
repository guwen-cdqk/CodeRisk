import asyncio
import json
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from test_github_gateway import BASE, HEAD, REPO, FakeGitHub

from app.analyzers.analyzer import PythonCodeAnalyzer
from app.core.config import Settings
from app.core.errors import ModuleError
from app.db.sqlite import CREATE_PUBLICATIONS, SQLiteReviewRepository
from app.integrations.github_comments import (
    MARKER as SUMMARY_MARKER,
)
from app.integrations.github_comments import PublishingGitHubGateway, render_summary
from app.main import create_app
from app.reviewers.fake import FakeReviewer
from app.schemas.models import (
    ChangedFile,
    Diagnostic,
    ErrorDetail,
    PullRequestData,
    ReviewReport,
    ReviewTask,
)
from app.services.coordinator import ReviewCoordinator

BOT_ID = 2026
PULL_PATH = f"/repos/{REPO}/pulls/1"
THREAD_PATH = f"/repos/{REPO}/issues/1/comments"
COMMENT_PATH = f"/repos/{REPO}/issues/comments/"
NEW_HEAD = "c" * 40


def comment(comment_id, body, author=BOT_ID):
    return {
        "id": comment_id,
        "body": body,
        "user": {"id": author},
        "html_url": f"https://github.com/{REPO}/pull/1#issuecomment-{comment_id}",
    }


class OfflineComments(FakeGitHub):
    def __init__(self):
        super().__init__()
        self.metadata.update(state="open", draft=False)
        self.latest = self.metadata
        self.comments = []
        self.http_calls = []
        self.writes = []
        self.on_list = None
        self.before_write = None
        self.after_write = None

    async def respond(self, request):
        assert request.url.host == "api.github.com"
        self.http_calls.append((request.method, request.url.path))
        path = request.url.path
        if path == "/user":
            return httpx.Response(200, json={"id": BOT_ID})
        if path == THREAD_PATH and request.method == "GET":
            if self.on_list is not None:
                self.on_list()
            assert request.url.params["per_page"] == "100"
            first = (int(request.url.params["page"]) - 1) * 100
            return httpx.Response(200, json=self.comments[first : first + 100])
        if request.method in ("POST", "PATCH"):
            self.writes.append((request.method, path))
            body = json.loads(request.content)["body"]
            if self.before_write is not None:
                rejected = await self.before_write(request, body)
                if rejected is not None:
                    return rejected
            if request.method == "POST":
                assert path == THREAD_PATH
                item = comment(2000 + len(self.comments), body)
                self.comments.append(item)
            else:
                assert path.startswith(COMMENT_PATH)
                comment_id = int(path.rsplit("/", 1)[1])
                item = next(entry for entry in self.comments if entry["id"] == comment_id)
                assert item["user"]["id"] == BOT_ID
                assert item["body"].startswith(f"{SUMMARY_MARKER}\n")
                item["body"] = body
            if self.after_write is not None:
                override = self.after_write(request)
                if override is not None:
                    return override
            return httpx.Response(201 if request.method == "POST" else 200, json=item)
        return super().__call__(request)


class OfflineReviewer:
    def __init__(self, status):
        self.status = status

    async def review(self, task_id, pr, analysis):
        return ReviewReport(
            task_id=task_id,
            base_sha=pr.base_sha,
            head_sha=pr.head_sha,
            status=self.status,
            summary="用于离线验证的报告摘要",
            findings=analysis.findings,
            diagnostics=[Diagnostic(code="PARTIAL", message="部分覆盖")]
            if self.status == "degraded"
            else [],
            error=ErrorDetail(code="REVIEW_FAILED", message="审查失败")
            if self.status == "failed"
            else None,
        )


def snapshot(head=HEAD, base=BASE):
    return PullRequestData(
        repository=REPO,
        number=1,
        title="合成 PR",
        base_ref="main",
        head_ref="feature",
        base_sha=base,
        head_sha=head,
    )


async def queue(store, pr, *, is_mock=False):
    task = ReviewTask(
        id=uuid4(),
        repository=pr.repository,
        pr_number=pr.number,
        base_sha=pr.base_sha,
        head_sha=pr.head_sha,
        status="queued",
        is_mock=is_mock,
    )
    return (await store.create_if_absent(task, pr))[0]


def stored_publication(path, task_id):
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        result = db.execute(
            "SELECT * FROM review_publications WHERE task_id = ?", (str(task_id),)
        ).fetchone()
        return dict(result) if result else None


def coordinator(store, client, status="completed"):
    gateway = PublishingGitHubGateway(client, allowed_repositories={REPO})
    return ReviewCoordinator(
        gateway, PythonCodeAnalyzer(), OfflineReviewer(status), store, publisher=gateway
    )


def earlier_summary():
    return render_summary(
        snapshot(),
        ReviewReport(
            task_id=uuid4(),
            base_sha=BASE,
            head_sha=HEAD,
            status="completed",
            summary="旧报告",
            generated_at=datetime(2026, 1, 1, tzinfo=UTC),
        ),
    )


def test_app_publishes_degraded_report_after_database_commit(tmp_path, monkeypatch):
    upstream = OfflineComments()
    database = tmp_path / "reviews.sqlite3"
    store = SQLiteReviewRepository(database)
    real_client = httpx.AsyncClient

    def offline_client(**kwargs):
        assert kwargs["headers"]["Authorization"] == "Bearer synthetic-token"
        return real_client(transport=httpx.MockTransport(upstream.respond), **kwargs)

    async def during_write(request, body):
        task = (await store.list_tasks(1, 0)).items[0]
        report = await store.get_report(task.id)
        assert report.status == task.status == "degraded"
        assert task.publication_status == "pending"
        assert str(task.id) in body
        assert report.base_sha in body and report.head_sha in body
        assert "**审查不完整（degraded）**" in body
        assert "用于离线验证的报告摘要" in body
        assert stored_publication(database, task.id)["write_digest"]

    upstream.before_write = during_write
    monkeypatch.setattr("app.main.httpx.AsyncClient", offline_client)
    settings = Settings(
        _env_file=None,
        mock_enabled=False,
        github_token="synthetic-token",
        github_allowed_repositories={REPO},
        github_publish_enabled=True,
        review_db=database,
        github_webhook_delivery_db=tmp_path / "deliveries.sqlite3",
    )
    with TestClient(create_app(settings, reviewer=OfflineReviewer("degraded"))) as client:
        response = client.post("/api/v1/reviews", json={"repository": REPO, "pr_number": 1})
        assert response.status_code == 202
        task_id = response.json()["id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            task = client.get(f"/api/v1/tasks/{task_id}").json()
            if task["publication_status"] == "published":
                break
            time.sleep(0.01)
        assert task["status"] == "degraded" and task["publication_status"] == "published"
        saved = client.get(f"/api/v1/tasks/{task_id}/report").json()
        assert saved["status"] == "degraded"
    state = stored_publication(database, task_id)
    assert state["comment_url"] == f"https://github.com/{REPO}/pull/1#issuecomment-2000"
    assert state["active"] == 0 and state["write_digest"] is None
    assert upstream.writes == [("POST", THREAD_PATH)]


@pytest.mark.parametrize("mutation", ["create", "edit"])
@pytest.mark.parametrize("failure", ["read_timeout", "connect_timeout", "503"])
def test_retry_and_confirmation_never_duplicate_comments(tmp_path, mutation, failure):
    upstream = OfflineComments()
    if mutation == "edit":
        upstream.comments.append(comment(9, earlier_summary()))

    async def fail_before(request, body):
        if len(upstream.writes) == 1 and failure == "connect_timeout":
            raise httpx.ConnectTimeout("超时", request=request)
        return None

    def fail_after(request):
        if len(upstream.writes) != 1:
            return
        if failure == "read_timeout":
            raise httpx.ReadTimeout("超时", request=request)
        if failure == "503":
            return httpx.Response(503, json={"message": "暂时不可用"})

    upstream.before_write = fail_before
    upstream.after_write = fail_after
    store = SQLiteReviewRepository(tmp_path / "reviews.sqlite3")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.respond)) as client:
            task = await queue(store, snapshot())
            await coordinator(store, client).run(task.id)
            assert (await store.get_task(task.id)).publication_status == "published"
            assert len(upstream.comments) == 1
            assert str(task.id) in upstream.comments[0]["body"]
            if mutation == "edit":
                assert upstream.comments[0]["id"] == 9
            count = 2 if failure == "connect_timeout" else 1
            assert upstream.writes == (
                [("PATCH", f"{COMMENT_PATH}9")] * count
                if mutation == "edit"
                else [("POST", THREAD_PATH)] * count
            )
            assert upstream.http_calls.count(("GET", THREAD_PATH)) >= 2

    asyncio.run(run())


@pytest.mark.parametrize("sha_field", ["base", "head"])
def test_shas_are_rechecked_after_comment_search(tmp_path, sha_field):
    upstream = OfflineComments()

    def move_snapshot():
        upstream.metadata[sha_field]["sha"] = NEW_HEAD

    upstream.on_list = move_snapshot
    store = SQLiteReviewRepository(tmp_path / "reviews.sqlite3")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.respond)) as client:
            task = await queue(store, snapshot())
            await coordinator(store, client).run(task.id)
            assert (await store.get_task(task.id)).publication_status == "not_requested"
            assert (await store.get_report(task.id)).status == "completed"
            assert stored_publication(store.path, task.id)["error_code"] == "STALE_SNAPSHOT"
            assert upstream.writes == []

    asyncio.run(run())


@pytest.mark.parametrize("state,draft", [("closed", False), ("open", True)])
def test_closed_or_draft_pr_is_skipped(tmp_path, state, draft):
    upstream = OfflineComments()
    upstream.metadata.update(state=state, draft=draft)
    store = SQLiteReviewRepository(tmp_path / "reviews.sqlite3")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.respond)) as client:
            task = await queue(store, snapshot())
            await coordinator(store, client).run(task.id)
            assert (await store.get_task(task.id)).publication_status == "not_requested"
            assert stored_publication(store.path, task.id)["error_code"] == "STALE_SNAPSHOT"
            assert upstream.writes == []

    asyncio.run(run())


@pytest.mark.parametrize("owned_count", [0, 1, 2])
def test_pagination_identity_and_duplicate_markers(tmp_path, owned_count):
    upstream = OfflineComments()
    upstream.comments = [comment(i, f"{SUMMARY_MARKER}\n人工评论", i) for i in range(1, 101)]
    upstream.comments.extend(comment(105 + i, earlier_summary()) for i in range(owned_count))
    upstream.comments.append(comment(200, f"引用文本\n{SUMMARY_MARKER}"))
    store = SQLiteReviewRepository(tmp_path / "reviews.sqlite3")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.respond)) as client:
            task = await queue(store, snapshot())
            await coordinator(store, client).run(task.id)
            assert upstream.http_calls.count(("GET", THREAD_PATH)) == 2
            assert all(
                item["body"] == f"{SUMMARY_MARKER}\n人工评论" for item in upstream.comments[:100]
            )
            assert upstream.comments[100 + owned_count]["body"] == f"引用文本\n{SUMMARY_MARKER}"
            state = stored_publication(store.path, task.id)
            if owned_count == 2:
                assert state["error_code"] == "GITHUB_COMMENT_AMBIGUOUS"
                assert upstream.writes == []
            elif owned_count == 1:
                assert upstream.writes == [("PATCH", f"{COMMENT_PATH}105")]
            else:
                assert upstream.writes == [("POST", THREAD_PATH)]

    asyncio.run(run())


def test_concurrent_snapshots_share_persisted_claim_and_comment(tmp_path):
    upstream = OfflineComments()
    store = SQLiteReviewRepository(tmp_path / "reviews.sqlite3")
    other_store = SQLiteReviewRepository(store.path)

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def block_old(request, body):
            if request.method == "POST":
                entered.set()
                await release.wait()

        upstream.before_write = block_old
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.respond)) as client:
            old = await queue(store, snapshot())
            new = await queue(other_store, snapshot(NEW_HEAD))
            first = asyncio.create_task(coordinator(store, client).run(old.id))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                upstream.metadata["head"]["sha"] = NEW_HEAD
                assert await other_store.claim_publication(old.id) == "done"
                second = asyncio.create_task(coordinator(other_store, client).run(new.id))
                async with asyncio.timeout(5):
                    while await other_store.get_report(new.id) is None:
                        await asyncio.sleep(0.01)
                assert await other_store.claim_publication(new.id) == "busy"
                assert upstream.writes == [("POST", THREAD_PATH)]
            finally:
                release.set()
            await asyncio.wait_for(asyncio.gather(first, second), 5)
            assert (await store.get_task(old.id)).publication_status == "published"
            assert (await other_store.get_task(new.id)).publication_status == "published"
            assert upstream.writes == [("POST", THREAD_PATH), ("PATCH", f"{COMMENT_PATH}2000")]
            assert len(upstream.comments) == 1 and str(new.id) in upstream.comments[0]["body"]

    asyncio.run(run())


@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_unconfirmed_write_blocks_later_publications_until_comment_is_visible(tmp_path, method):
    upstream = OfflineComments()
    if method == "PATCH":
        upstream.comments.append(comment(98, earlier_summary()))
    store = SQLiteReviewRepository(tmp_path / "reviews.sqlite3")
    delayed = []

    async def ambiguous(request, body):
        if not delayed:
            assert request.method == method
            delayed.append(comment(98, body))
            raise httpx.ReadTimeout("超时", request=request)

    upstream.before_write = ambiguous

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.respond)) as client:
            first = await queue(store, snapshot())
            await coordinator(store, client).run(first.id)
            pending = stored_publication(store.path, first.id)
            assert (
                pending["error_code"] == "GITHUB_PUBLICATION_UNCERTAIN" and pending["write_digest"]
            )

            reopened = SQLiteReviewRepository(store.path)
            upstream.metadata["head"]["sha"] = NEW_HEAD
            second = await queue(reopened, snapshot(NEW_HEAD))
            await coordinator(reopened, client).run(second.id)
            assert (await reopened.get_task(second.id)).publication_status == "failed"
            assert len(upstream.writes) == len(delayed) == 1

            upstream.comments[:] = delayed
            upstream.metadata["head"]["sha"] = "d" * 40
            third = await queue(reopened, snapshot("d" * 40))
            await coordinator(reopened, client).run(third.id)
            assert (await reopened.get_task(third.id)).publication_status == "published"
            assert stored_publication(store.path, first.id)["write_digest"] is None
            first_path = THREAD_PATH if method == "POST" else f"{COMMENT_PATH}98"
            assert upstream.writes == [(method, first_path), ("PATCH", f"{COMMENT_PATH}98")]

    asyncio.run(run())


def test_permission_failure_preserves_report_and_releases_unwritten_intent(tmp_path):
    upstream = OfflineComments()
    store = SQLiteReviewRepository(tmp_path / "reviews.sqlite3")

    async def forbidden(request, body):
        return httpx.Response(403, json={"message": "令牌内容不应记录"})

    upstream.before_write = forbidden

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.respond)) as client:
            task = await queue(store, snapshot())
            await coordinator(store, client).run(task.id)
            fresh = await store.get_task(task.id)
            report = await store.get_report(task.id)
            state = stored_publication(store.path, task.id)
            assert fresh.status == report.status == "completed"
            assert fresh.error is report.error is None
            assert fresh.publication_status == "failed"
            assert state["error_code"] == "GITHUB_FORBIDDEN" and state["write_digest"] is None
            assert not upstream.comments

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["review", "reserve", "finish"])
def test_database_failures_do_not_lose_report_or_allow_a_blind_write(tmp_path, stage):
    upstream = OfflineComments()
    store = SQLiteReviewRepository(tmp_path / "reviews.sqlite3")

    async def run():
        task = await queue(store, snapshot())
        with closing(sqlite3.connect(store.path)) as db:
            db.execute(CREATE_PUBLICATIONS)
            trigger = {
                "review": "UPDATE OF report_json ON review_tasks",
                "reserve": "UPDATE OF write_digest ON review_publications WHEN NEW.active = 1",
                "finish": "UPDATE OF active ON review_publications WHEN NEW.active = 0",
            }[stage]
            db.execute(f"""
                CREATE TRIGGER reject_pub BEFORE {trigger}
                BEGIN SELECT RAISE(ABORT, '模拟写入失败'); END
            """)
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.respond)) as client:
            review = coordinator(store, client)
            if stage == "reserve":
                await review.run(task.id)
            else:
                with pytest.raises(ModuleError) as caught:
                    await review.run(task.id)
                assert caught.value.code == "REVIEW_STORE_UNAVAILABLE"
            task_after = await store.get_task(task.id)
            if stage == "review":
                assert task_after.status == "running"
                assert await store.get_report(task.id) is None
                assert upstream.http_calls == []
                return

            assert (await store.get_report(task.id)).status == "completed"
            assert task_after.status == "completed"
            state = stored_publication(store.path, task.id)
            if stage == "reserve":
                assert task_after.publication_status == "failed"
                assert state["error_code"] == "REVIEW_STORE_UNAVAILABLE"
                assert upstream.writes == []
            else:
                assert task_after.publication_status == "pending"
                assert state["active"] == 1 and state["write_digest"]
                assert upstream.writes == [("POST", THREAD_PATH)]
                reopened = SQLiteReviewRepository(store.path)
                next_task = await queue(reopened, snapshot(NEW_HEAD))
                await reopened.claim(next_task.id)
                new_report = await OfflineReviewer("completed").review(
                    next_task.id,
                    snapshot(NEW_HEAD),
                    PythonCodeAnalyzer().analyze(snapshot(NEW_HEAD)),
                )
                await reopened.finish(new_report)
                assert await reopened.claim_publication(next_task.id) == "busy"

    asyncio.run(run())


@pytest.mark.parametrize("case", ["failed", "mock", "sha_mismatch"])
def test_gateway_rejects_ineligible_reports_without_http(case):
    pr = snapshot()
    report = ReviewReport(
        task_id=uuid4(),
        base_sha=BASE,
        head_sha=HEAD,
        status="completed",
        summary="测试",
    )
    if case == "failed":
        report = report.model_copy(
            update={"status": "failed", "error": ErrorDetail(code="FAILED", message="测试失败")}
        )
    elif case == "mock":
        report = report.model_copy(update={"is_mock": True})
    else:
        report = report.model_copy(update={"base_sha": NEW_HEAD})
    upstream = OfflineComments()

    async def run():
        async def reserve(*args):
            pytest.fail("不应认领不合格的报告")

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.respond)) as client:
            gateway = PublishingGitHubGateway(client, allowed_repositories={REPO})
            with pytest.raises(ModuleError) as caught:
                await gateway.publish_report(pr, report, reserve_write=reserve)
            assert caught.value.code == "REPORT_NOT_PUBLISHABLE"
            assert upstream.http_calls == []

    asyncio.run(run())


@pytest.mark.parametrize("case", ["disabled", "failed", "mock"])
def test_coordinator_does_not_schedule_ineligible_publications(tmp_path, case):
    upstream = OfflineComments()
    store = SQLiteReviewRepository(tmp_path / "reviews.sqlite3")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.respond)) as client:
            worker = coordinator(store, client)
            pr = snapshot()
            if case == "disabled":
                worker.publisher = None
            if case == "mock":
                worker.reviewer = FakeReviewer()
                worker.reviewer_is_mock = True
            if case == "failed":
                pr.files.append(ChangedFile(path="src/unavailable.py", status="modified"))
            task = await queue(store, pr, is_mock=case == "mock")
            await worker.run(task.id)
            saved = await store.get_report(task.id)
            assert saved.status == ("failed" if case == "failed" else "completed")
            assert (await store.get_task(task.id)).publication_status == "not_requested"
            assert upstream.http_calls == []

    asyncio.run(run())


def test_reviewer_cannot_change_the_publication_target(tmp_path):
    upstream = OfflineComments()
    store = SQLiteReviewRepository(tmp_path / "reviews.sqlite3")

    class MutatingReviewer(OfflineReviewer):
        async def review(self, task_id, pr, analysis):
            report = await super().review(task_id, pr, analysis)
            pr.number = 2
            return report

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.respond)) as client:
            worker = coordinator(store, client)
            worker.reviewer = MutatingReviewer("completed")
            task = await queue(store, snapshot())
            await worker.run(task.id)
            assert (await store.get_task(task.id)).publication_status == "published"
            assert upstream.writes == [("POST", THREAD_PATH)]

    asyncio.run(run())


def test_exact_comment_body_is_confirmed_without_writing(tmp_path):
    upstream = OfflineComments()
    store = SQLiteReviewRepository(tmp_path / "reviews.sqlite3")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream.respond)) as client:
            pr = snapshot()
            task = await queue(store, pr)
            analysis = PythonCodeAnalyzer().analyze(pr)
            report = await OfflineReviewer("completed").review(task.id, pr, analysis)
            upstream.comments.append(comment(19, render_summary(pr, report)))

            class FixedReviewer:
                async def review(self, task_id, pr, analysis):
                    return report

            worker = coordinator(store, client)
            worker.reviewer = FixedReviewer()
            await worker.run(task.id)
            assert (await store.get_task(task.id)).publication_status == "published"
            assert upstream.writes == []

    asyncio.run(run())
