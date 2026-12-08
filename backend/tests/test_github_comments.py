"""Publication tests use synthetic HTTP only. No real PR comments or model calls."""

import asyncio
import copy
import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from app.core.errors import ModuleError
from app.integrations.github import DEFAULT_LIMITS
from app.integrations.github_comments import (
    MARKER,
    MAX_BODY_BYTES,
    PublishingGitHubGateway,
    render_summary,
)
from app.schemas.models import Diagnostic, ErrorDetail, PullRequestData, ReviewReport


@pytest.fixture
def inputs():
    sample = json.loads((Path(__file__).parent / "fixtures/review_example.json").read_text("utf-8"))
    pr = PullRequestData.model_validate(sample["pull_request"])
    report = ReviewReport.model_validate(sample["report"])
    report.is_mock = False  # Synthetic stand-in for a completed official reviewer.
    return pr, report


class FakeComments:
    def __init__(self, pr):
        self.pr = pr
        self.actor = 17
        self.comments = []
        self.requests = []
        self.writes = []
        self.mode = "ok"
        self.pr_calls = 0
        self.changed_on_recheck = False
        self.state = "open"
        self.draft = False
        self.pages = None

    def comment(self, body, *, id=99, actor=None):
        return {
            "id": id,
            "body": body,
            "user": {"id": actor or self.actor},
            "html_url": f"https://github.com/{self.pr.repository}/pull/{self.pr.number}#issuecomment-{id}",
        }

    def __call__(self, request):
        self.requests.append(request)
        assert request.url.host == "api.github.com"
        assert request.headers["authorization"] == "Bearer synthetic-github-token"
        path = request.url.path
        if path == "/user":
            return httpx.Response(200, json={"id": self.actor})
        if path.endswith(f"/pulls/{self.pr.number}"):
            self.pr_calls += 1
            head = "c" * 40 if self.changed_on_recheck and self.pr_calls >= 2 else self.pr.head_sha
            return httpx.Response(
                200,
                json={
                    "number": self.pr.number,
                    "state": self.state,
                    "draft": self.draft,
                    "base": {"sha": self.pr.base_sha, "repo": {"full_name": self.pr.repository}},
                    "head": {"sha": head},
                },
            )
        if request.method == "GET" and path.endswith("/comments"):
            page = int(request.url.params["page"])
            return httpx.Response(
                200,
                json=self.pages[page - 1]
                if self.pages
                else self.comments[(page - 1) * 100 : page * 100],
            )
        if request.method in ("POST", "PATCH"):
            self.writes.append(request)
            if self.mode in ("403", "429", "503", "408"):
                return httpx.Response(int(self.mode), json={"message": "PRIVATE_REMOTE_BODY"})
            body = json.loads(request.content)["body"]
            if request.method == "POST":
                comment = self.comment(body)
                if self.mode != "timeout_before":
                    self.comments.append(comment)
                if self.mode.startswith("timeout"):
                    raise httpx.ReadTimeout("PRIVATE_REMOTE_BODY", request=request)
                if self.mode == "bad_response":
                    return httpx.Response(201, json={"secret": "PRIVATE_REMOTE_BODY"})
                return httpx.Response(201, json=comment)
            id = int(path.rsplit("/", 1)[1])
            comment = next(c for c in self.comments if c["id"] == id)
            comment["body"] = body
            if self.mode == "patch_timeout":
                raise httpx.ReadTimeout("PRIVATE_REMOTE_BODY", request=request)
            return httpx.Response(200, json=comment)
        raise AssertionError(f"Unexpected synthetic request {request.method} {path}")


def run(pr, action, *, limits=DEFAULT_LIMITS, pages=10, allowed=True):
    async def execute():
        upstream = FakeComments(pr)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(upstream),
            headers={"Authorization": "Bearer synthetic-github-token"},
        ) as client:
            gateway = PublishingGitHubGateway(
                client,
                allowed_repositories=frozenset({pr.repository}) if allowed else frozenset(),
                limits=limits,
                max_comment_pages=pages,
            )
            return await action(gateway, upstream)

    return asyncio.run(execute())


def test_create_repeat_update_and_concurrency(inputs):
    pr, report = inputs

    async def action(gateway, upstream):
        links = await asyncio.gather(*(gateway.publish_report(pr, report) for _ in range(3)))
        assert len(set(links)) == 1 and len(upstream.writes) == 1
        assert upstream.writes[0].method == "POST"
        newer = report.model_copy(deep=True)
        newer.generated_at += timedelta(seconds=1)
        newer.summary = "Changed result"
        assert await gateway.publish_report(pr, newer) == links[0]
        assert [r.method for r in upstream.writes] == ["POST", "PATCH"]
        assert upstream.comments[0]["body"] == render_summary(pr, newer)

    run(pr, action)


@pytest.mark.parametrize("case", ["human", "foreign_marker", "quoted_marker"])
def test_human_or_other_author_comments_are_never_modified(inputs, case):
    pr, report = inputs

    async def action(gateway, upstream):
        body = "Human comment" if case == "human" else render_summary(pr, report)
        if case == "quoted_marker":
            body = "Example:\n" + body
        original = upstream.comment(body, id=5, actor=999 if case == "foreign_marker" else None)
        upstream.comments.append(copy.deepcopy(original))
        await gateway.publish_report(pr, report)
        assert upstream.comments[0] == original
        assert upstream.writes[0].method == "POST"

    run(pr, action)


@pytest.mark.parametrize(
    "case", ["mock", "failed", "wrong_sha", "naive", "invalid_copy", "not_allowed"]
)
def test_unpublishable_input_never_contacts_github(inputs, case):
    pr, report = inputs
    if case == "mock":
        report.is_mock = True
    elif case == "failed":
        report.status = "failed"
        report.error = ErrorDetail(code="ANALYSIS_FAILED", message="Analysis failed")
    elif case == "wrong_sha":
        report.head_sha = "c" * 40
    elif case == "naive":
        report.generated_at = report.generated_at.replace(tzinfo=None)
    elif case == "invalid_copy":
        report.findings[0].severity = "invalid"

    async def action(gateway, upstream):
        with pytest.raises(ModuleError):
            await gateway.publish_report(pr, report)
        assert upstream.requests == []

    run(pr, action, allowed=case != "not_allowed")


@pytest.mark.parametrize(
    "case",
    [
        "closed",
        "draft",
        "head",
        "base",
        "during_fetch",
        "newer_comment",
        "duplicate",
        "invalid_metadata",
    ],
)
def test_stale_or_ambiguous_publication_never_writes(inputs, case):
    pr, report = inputs

    async def action(gateway, upstream):
        target = pr.model_copy(deep=True)
        if case == "closed":
            upstream.state = "closed"
        elif case == "draft":
            upstream.draft = True
        elif case in ("head", "base"):
            setattr(target, case + "_sha", "c" * 40)
            setattr(report, case + "_sha", "c" * 40)
        elif case == "during_fetch":
            upstream.changed_on_recheck = True
        else:
            saved = report.model_copy(deep=True)
            if case == "newer_comment":
                saved.generated_at += timedelta(seconds=1)
            body = render_summary(pr, saved)
            if case == "invalid_metadata":
                body = MARKER + "\nmalformed"
            upstream.comments = [upstream.comment(body)]
            if case == "duplicate":
                upstream.comments.append(upstream.comment(body, id=100))
        with pytest.raises(ModuleError):
            await gateway.publish_report(target, report)
        assert not upstream.writes

    run(pr, action)


@pytest.mark.parametrize("case", ["timeout_after", "timeout_before", "bad_response", "503", "408"])
def test_uncertain_create_is_reconciled_without_blind_post(inputs, case):
    pr, report = inputs

    async def action(gateway, upstream):
        upstream.mode = case
        with pytest.raises(ModuleError) as error:
            await gateway.publish_report(pr, report)
        assert error.value.code == "GITHUB_PUBLICATION_UNCERTAIN"
        assert "PRIVATE" not in error.value.message
        upstream.mode = "ok"
        if upstream.comments:
            await gateway.publish_report(pr, report)
        else:
            with pytest.raises(ModuleError, match="uncertain"):
                await gateway.publish_report(pr, report)
        assert len(upstream.writes) == 1

    run(pr, action)


@pytest.mark.parametrize(
    "status,code", [("403", "GITHUB_FORBIDDEN"), ("429", "GITHUB_RATE_LIMITED")]
)
def test_definite_rejection_allows_later_retry_and_sanitizes_body(inputs, status, code):
    pr, report = inputs

    async def action(gateway, upstream):
        upstream.mode = status
        with pytest.raises(ModuleError) as error:
            await gateway.publish_report(pr, report)
        assert error.value.code == code and "PRIVATE" not in error.value.message
        upstream.mode = "ok"
        await gateway.publish_report(pr, report)
        assert len(upstream.comments) == 1

    run(pr, action)


def test_pagination_finds_owned_comment_and_page_budget_fails_closed(inputs):
    pr, report = inputs

    async def paged(gateway, upstream):
        upstream.comments = [upstream.comment("Human", id=i + 1, actor=999) for i in range(100)]
        owned = upstream.comment(render_summary(pr, report), id=101)
        upstream.comments.append(owned)
        assert await gateway.publish_report(pr, report) == owned["html_url"]
        assert not upstream.writes

    run(pr, paged)

    async def capped(gateway, upstream):
        upstream.comments = [upstream.comment("Human", id=i + 1, actor=999) for i in range(100)]
        with pytest.raises(ModuleError) as error:
            await gateway.publish_report(pr, report)
        assert error.value.code == "GITHUB_COMMENT_LIMIT" and not upstream.writes

    run(pr, capped, pages=1)


def test_invalid_return_url_or_author_is_not_accepted(inputs):
    pr, report = inputs

    async def action(gateway, upstream):
        owned = upstream.comment(render_summary(pr, report))
        owned["html_url"] = "https://attacker.invalid/"
        upstream.comments.append(owned)
        with pytest.raises(ModuleError):
            await gateway.publish_report(pr, report)
        assert not upstream.writes

    run(pr, action)


def test_render_is_bounded_fenced_and_explains_degraded_empty_result(inputs):
    pr, report = inputs
    report.status = "degraded"
    report.diagnostics = [Diagnostic(code="LIMIT", message="<img src=x> @someone")]
    report.summary = "```\n@someone\n<script>alert(1)</script>\n```"
    item = report.findings[0]
    item.evidence = "`" * 4500
    item.reason = "原因" * 4000
    report.findings = [item.model_copy(deep=True) for _ in range(100)]
    body = render_summary(pr, report)
    assert len(body.encode("utf-8")) <= MAX_BODY_BYTES
    assert "审查不完整" in body and "内容已截断" in body
    assert "````text\n```\n@someone" in body
    assert "已展示 100/100" not in body
    assert "localhost" not in body
    report.findings.clear()
    body = render_summary(pr, report)
    assert "已展示 0/0" in body and "空发现不代表" in body


def test_successful_report_storage_survives_publication_failure(inputs, tmp_path):
    from app.db.sqlite import SQLiteReviewRepository
    from app.schemas.models import ReviewTask

    pr, report = inputs

    async def action(gateway, upstream):
        repository = SQLiteReviewRepository(tmp_path / "reviews.sqlite3")
        task = ReviewTask(
            id=report.task_id,
            repository=pr.repository,
            pr_number=pr.number,
            base_sha=pr.base_sha,
            head_sha=pr.head_sha,
            status="queued",
            is_mock=False,
        )
        await repository.create_if_absent(task, pr)
        await repository.claim(task.id)
        await repository.finish(report)
        upstream.mode = "403"
        with pytest.raises(ModuleError):
            await gateway.publish_report(pr, report)
        assert await repository.get_report(task.id) == report
        saved = await repository.get_task(task.id)
        assert saved.status == "completed" and saved.publication_status == "not_requested"

    run(pr, action)


def test_equal_timestamp_different_task_is_not_overwritten(inputs):
    pr, report = inputs

    async def action(gateway, upstream):
        other = report.model_copy(deep=True)
        other.task_id = uuid4()
        upstream.comments.append(upstream.comment(render_summary(pr, other)))
        with pytest.raises(ModuleError) as error:
            await gateway.publish_report(pr, report)
        assert error.value.code == "STALE_REPORT" and not upstream.writes

    run(pr, action)


def test_existing_crlf_summary_is_updated_instead_of_duplicated(inputs):
    pr, report = inputs

    async def action(gateway, upstream):
        upstream.comments.append(upstream.comment(render_summary(pr, report).replace("\n", "\r\n")))
        await gateway.publish_report(pr, report)
        assert len(upstream.comments) == 1 and upstream.writes[0].method == "PATCH"

    run(pr, action)


def test_patch_timeout_is_reconciled_without_second_write(inputs):
    pr, report = inputs

    async def action(gateway, upstream):
        older = report.model_copy(deep=True)
        older.generated_at -= timedelta(seconds=1)
        upstream.comments.append(upstream.comment(render_summary(pr, older)))
        upstream.mode = "patch_timeout"
        with pytest.raises(ModuleError):
            await gateway.publish_report(pr, report)
        upstream.mode = "ok"
        await gateway.publish_report(pr, report)
        assert len(upstream.writes) == 1 and upstream.writes[0].method == "PATCH"

    run(pr, action)


def test_success_response_byte_limit_is_treated_as_uncertain(inputs):
    pr, report = inputs

    async def action(gateway, upstream):
        with pytest.raises(ModuleError) as error:
            await gateway.publish_report(pr, report)
        assert error.value.code == "GITHUB_PUBLICATION_UNCERTAIN"
        assert len(upstream.writes) == 1

    run(pr, action, limits=replace(DEFAULT_LIMITS, max_response_bytes=1024))


@pytest.mark.parametrize("actor", [True, "17"])
def test_identity_must_be_a_real_numeric_user_id(inputs, actor):
    pr, report = inputs

    async def action(gateway, upstream):
        upstream.actor = actor
        with pytest.raises(ModuleError):
            await gateway.publish_report(pr, report)
        assert not upstream.writes

    run(pr, action)


def test_total_deadline_and_cancellation_do_not_blindly_create(inputs):
    pr, report = inputs

    async def execute():
        upstream = FakeComments(pr)
        started, release = asyncio.Event(), asyncio.Event()
        writes = 0

        async def slow(request):
            nonlocal writes
            if request.method == "POST":
                writes += 1
                started.set()
                await release.wait()
            return upstream(request)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(slow),
            headers={"Authorization": "Bearer synthetic-github-token"},
        ) as client:
            gateway = PublishingGitHubGateway(
                client, allowed_repositories=frozenset({pr.repository})
            )
            worker = asyncio.create_task(gateway.publish_report(pr, report))
            await asyncio.wait_for(started.wait(), 2)
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
            with pytest.raises(ModuleError, match="uncertain"):
                await gateway.publish_report(pr, report)
            assert writes == 1

        async def stalled(request):
            await asyncio.sleep(1)
            return upstream(request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(stalled)) as client:
            gateway = PublishingGitHubGateway(
                client,
                allowed_repositories=frozenset({pr.repository}),
                limits=replace(DEFAULT_LIMITS, snapshot_timeout=0.01),
            )
            with pytest.raises(ModuleError) as error:
                await gateway.publish_report(pr, report)
            assert error.value.code == "GITHUB_TIMEOUT"

    asyncio.run(execute())


def test_fetch_analyze_review_save_then_publish_with_real_internal_modules(tmp_path):
    from p0_demo import static_review_upstream

    from app.analyzers.analyzer import PythonCodeAnalyzer
    from app.db.sqlite import SQLiteReviewRepository
    from app.reviewers.ai_reviewer import AIReviewer
    from app.reviewers.provider import ModelReply, ReviewDraft, ReviewerSettings
    from app.schemas.models import ReviewTask

    async def execute():
        upstream = static_review_upstream()
        for metadata in (upstream.metadata, upstream.latest):
            metadata.update(state="open", draft=False)
        publication = None

        def dispatch(request):
            if request.url.path == "/user" or "/issues/" in request.url.path:
                return publication(request)
            return upstream(request)

        class OfflineModel:
            async def generate(self, request):
                return ModelReply(
                    ReviewDraft(summary="Offline only", findings=[]),
                    "offline",
                    request.prompt_version,
                    None,
                )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(dispatch),
            headers={"Authorization": "Bearer synthetic-github-token"},
        ) as client:
            gateway = PublishingGitHubGateway(client, allowed_repositories=frozenset({"demo/repo"}))
            pr = await gateway.fetch_pull_request("demo/repo", 1)
            publication = FakeComments(pr)
            repository = SQLiteReviewRepository(tmp_path / "reviews.sqlite3")
            task = ReviewTask(
                id=uuid4(),
                repository=pr.repository,
                pr_number=pr.number,
                base_sha=pr.base_sha,
                head_sha=pr.head_sha,
                status="queued",
                is_mock=False,
            )
            await repository.create_if_absent(task, pr)
            await repository.claim(task.id)
            analysis = PythonCodeAnalyzer().analyze(pr)
            report = await AIReviewer(OfflineModel(), ReviewerSettings(_env_file=None)).review(
                task.id, pr, analysis
            )
            await repository.finish(report)
            url = await gateway.publish_report(pr, await repository.get_report(task.id))
            assert url.startswith("https://github.com/demo/repo/pull/1#issuecomment-")
            assert len(publication.writes) == 1
            assert "PY-DEFAULT-001" == report.findings[0].rule_id
            assert "def collect(items=[]):" in publication.comments[0]["body"]
            assert "PY-DEFAULT-001" in publication.comments[0]["body"]
            assert await repository.get_report(task.id) == report

    asyncio.run(execute())
