"""Durable review admission and in-process execution."""

import asyncio
import logging
from collections.abc import Callable, Coroutine
from typing import Any
from uuid import UUID, uuid4

from anyio import to_thread

from app.core.async_work import finish_started
from app.core.errors import ModuleError
from app.schemas.models import (
    AnalysisResult,
    CreateReviewRequest,
    Diagnostic,
    ErrorDetail,
    PullRequestData,
    RetryTaskRequest,
    ReviewReport,
    ReviewTask,
    TaskStatus,
)
from app.services.contracts import (
    AIReviewer,
    CodeAnalyzer,
    PublicationIntent,
    PullRequestSource,
    ReportPublisher,
    ReviewRepository,
    SnapshotVerifier,
)
from app.services.webhook_events import WebhookSnapshot

logger = logging.getLogger(__name__)
PUBLICATION_LOCK_WAIT = 50.0
PUBLICATION_SKIPPED = frozenset({"STALE_SNAPSHOT", "STALE_REPORT"})


def _error_detail(error: Exception, code: str, message: str) -> ErrorDetail:
    if isinstance(error, ModuleError):
        return ErrorDetail(code=error.code, message=error.message, retryable=error.retryable)
    return ErrorDetail(code=code, message=message)


class ReviewCoordinator:
    def __init__(
        self,
        gateway: PullRequestSource | None,
        analyzer: CodeAnalyzer | None,
        reviewer: AIReviewer,
        repository: ReviewRepository,
        *,
        reviewer_is_mock: bool = False,
        reviewer_timeout: float = 60,
        publisher: ReportPublisher | None = None,
        snapshot_verifier: SnapshotVerifier | None = None,
    ) -> None:
        self.gateway = gateway
        self.analyzer = analyzer
        self.reviewer = reviewer
        self.repository = repository
        self.reviewer_is_mock = reviewer_is_mock
        self.reviewer_timeout = reviewer_timeout
        self.publisher = publisher
        self.snapshot_verifier = snapshot_verifier
        self._running = asyncio.Semaphore(1)
        self._scheduled: set[asyncio.Task[None]] = set()
        self._admissions: set[asyncio.Task[ReviewTask]] = set()
        self._closing = False

    async def submit(self, request: CreateReviewRequest) -> ReviewTask:
        return await self._submit(request.repository, request.pr_number)

    async def submit_webhook(self, snapshot: WebhookSnapshot) -> ReviewTask:
        existing = await self.repository.find_snapshot(
            snapshot.repository, snapshot.pr_number, snapshot.base_sha, snapshot.head_sha
        )
        if existing is not None:
            return existing
        return await self._submit(snapshot.repository, snapshot.pr_number, expected=snapshot)

    async def _submit(
        self, repository: str, number: int, *, expected: WebhookSnapshot | None = None
    ) -> ReviewTask:
        if self.gateway is None:
            raise ModuleError("NOT_CONFIGURED", "GitHub credentials are missing", status_code=503)
        if self.analyzer is None:
            raise ModuleError("NOT_CONFIGURED", "Code analysis is not configured", status_code=503)

        pr = await self.gateway.fetch_pull_request(repository, number)
        if pr.repository.lower() != repository.lower() or pr.number != number:
            raise ModuleError("PR_SNAPSHOT_MISMATCH", "Snapshot does not match the requested PR")
        if expected is not None and (pr.base_sha, pr.head_sha) != (
            expected.base_sha,
            expected.head_sha,
        ):
            raise ModuleError(
                "WEBHOOK_SNAPSHOT_MISMATCH",
                "GitHub snapshot differs from the webhook snapshot",
                status_code=409,
            )

        task = ReviewTask(
            id=uuid4(),
            repository=pr.repository.lower(),
            pr_number=pr.number,
            base_sha=pr.base_sha,
            head_sha=pr.head_sha,
            status=TaskStatus.QUEUED,
            is_mock=self.reviewer_is_mock,
        )

        async def accept() -> ReviewTask:
            queued, created = await self.repository.create_if_absent(task, pr)
            if created:
                self._schedule(queued.id, self.run(queued.id, attempt=queued.attempt))
            return queued

        return await self._admit(accept)

    async def _admit(self, accept: Callable[[], Coroutine[Any, Any, ReviewTask]]) -> ReviewTask:
        if self._closing:
            raise ModuleError(
                "REVIEW_WORKER_STOPPING", "Review service is stopping", status_code=503
            )
        # 将提交和调度放在同一个受跟踪的任务中，避免客户端断开后留下无人执行的任务。
        admission = asyncio.create_task(accept())
        self._admissions.add(admission)
        admission.add_done_callback(self._admissions.discard)
        return await finish_started(admission)

    def _schedule(self, task_id: UUID, work: Coroutine[Any, Any, None]) -> None:
        worker = asyncio.create_task(work, name=str(task_id))
        self._scheduled.add(worker)
        worker.add_done_callback(self._worker_done)

    async def retry(self, task_id: UUID, request: RetryTaskRequest) -> ReviewTask:
        task = await self.repository.get_task(task_id)
        if task is None:
            raise ModuleError("TASK_NOT_FOUND", "Task not found", status_code=404)
        verifier = self.snapshot_verifier
        publisher = self.publisher
        if request.scope == "review":
            if (
                task.status not in (TaskStatus.FAILED, TaskStatus.DEGRADED)
                or task.publication_status == "pending"
                or task.is_mock != self.reviewer_is_mock
            ):
                raise ModuleError("RETRY_CONFLICT", "Review cannot be retried now", status_code=409)
            if self.analyzer is None:
                raise ModuleError(
                    "NOT_CONFIGURED", "Code analysis is not configured", status_code=503
                )
        else:
            if (
                task.status not in (TaskStatus.COMPLETED, TaskStatus.DEGRADED)
                or task.is_mock
                or task.publication_status != "failed"
            ):
                raise ModuleError(
                    "RETRY_CONFLICT", "Publication cannot be retried now", status_code=409
                )
            if publisher is None:
                raise ModuleError(
                    "NOT_CONFIGURED", "Publication is not configured", status_code=503
                )
        if verifier is None:
            raise ModuleError(
                "NOT_CONFIGURED", "Snapshot verification is unavailable", status_code=503
            )
        pr = await self.repository.get_snapshot(task.id)
        if pr is None:
            raise ModuleError(
                "SNAPSHOT_UNAVAILABLE", "Review snapshot is unavailable", status_code=409
            )

        intent = (
            await self.repository.get_publication_intent(task)
            if request.scope == "publication"
            else None
        )
        if intent is None:
            await verifier.check_current_snapshot(pr)

        async def accept() -> ReviewTask:
            if request.scope == "review":
                queued = await self.repository.retry_review(task.id, task.attempt)
                self._schedule(task.id, self.run(task.id, attempt=queued.attempt, recheck=True))
                return queued
            assert publisher is not None
            pending, report, unresolved = await self.repository.retry_publication(
                task.id,
                task.attempt,
                task.publication_attempt,
                reconciliation_only=intent is not None,
            )
            self._schedule(
                task.id, self._perform_publication(publisher, pr, report, intent=unresolved)
            )
            return pending

        return await self._admit(accept)

    def _worker_done(self, worker: asyncio.Task[None]) -> None:
        self._scheduled.discard(worker)
        if not worker.cancelled() and (error := worker.exception()) is not None:
            logger.error(
                "Review worker failed task_id=%s error_type=%s",
                worker.get_name(),
                type(error).__name__,
            )

    async def close(self) -> None:
        self._closing = True
        try:
            await finish_started(asyncio.gather(*self._admissions, return_exceptions=True))
        finally:
            workers = tuple(self._scheduled)
            for worker in workers:
                worker.cancel()
            await finish_started(asyncio.gather(*workers, return_exceptions=True))

    async def run(
        self, task_id: UUID, *, attempt: int | None = None, recheck: bool = False
    ) -> None:
        analyzer = self.analyzer
        if analyzer is None:
            raise ModuleError("NOT_CONFIGURED", "Code analysis is not configured", status_code=503)
        async with self._running:
            claimed = await self.repository.claim(task_id, attempt=attempt)
            if claimed is None:
                return
            task, pr = claimed
            if recheck:
                try:
                    assert self.snapshot_verifier is not None
                    await self.snapshot_verifier.check_current_snapshot(pr)
                except Exception as error:
                    detail = _error_detail(error, "SNAPSHOT_CHECK_FAILED", "Snapshot check failed")
                    await self.repository.finish(self._failed(task, detail))
                    return
            report = await self._review(task, pr, analyzer)
            await self.repository.finish(report)

        if self.publisher is not None and not report.is_mock and report.status != "failed":
            await self._publish(self.publisher, pr, report, task.attempt)

    async def _publish(
        self, publisher: ReportPublisher, pr: PullRequestData, report: ReviewReport, attempt: int
    ) -> None:
        task_id = report.task_id
        loop = asyncio.get_running_loop()
        deadline = loop.time() + PUBLICATION_LOCK_WAIT
        while True:
            claim = await self.repository.claim_publication(
                task_id, fail_if_busy=loop.time() >= deadline, attempt=attempt
            )
            if claim != "busy":
                break
            await asyncio.sleep(0.1)
        if claim == "claimed":
            await self._perform_publication(publisher, pr, report)

    async def _perform_publication(
        self,
        publisher: ReportPublisher,
        pr: PullRequestData,
        report: ReviewReport,
        *,
        intent: PublicationIntent | None = None,
    ) -> None:
        task_id = report.task_id
        try:
            if intent is not None:
                comment_url = await publisher.reconcile_publication(pr, intent.digest)
                if comment_url is None:
                    raise ModuleError(
                        "GITHUB_PUBLICATION_UNCERTAIN", "Comment write could not be confirmed"
                    )
            else:
                comment_url = await publisher.publish_report(
                    pr, report, reserve_write=self.repository.reserve_comment_write
                )
        except ModuleError as error:
            await self.repository.finish_publication(
                task_id,
                "not_requested"
                if intent is None and error.code in PUBLICATION_SKIPPED
                else "failed",
                error_code=error.code,
                clear_intent=intent is None and error.code != "GITHUB_PUBLICATION_UNCERTAIN",
            )
        except Exception:
            await self.repository.finish_publication(
                task_id, "failed", error_code="PUBLICATION_UNEXPECTED_ERROR"
            )
        else:
            if intent is not None:
                await self.repository.confirm_publication(task_id, intent, comment_url)
            else:
                await self.repository.finish_publication(
                    task_id, "published", comment_url=comment_url, clear_intent=True
                )

    async def _review(
        self, task: ReviewTask, pr: PullRequestData, analyzer: CodeAnalyzer
    ) -> ReviewReport:
        try:
            result = await to_thread.run_sync(analyzer.analyze, pr.model_copy(deep=True))
            if not isinstance(result, AnalysisResult):
                raise TypeError("Analyzer must return AnalysisResult")
            analysis = AnalysisResult.model_validate(result.model_dump(warnings=False))
            if analysis.head_sha != task.head_sha:
                raise ModuleError("ANALYSIS_SHA_MISMATCH", "Analysis does not match the snapshot")
        except Exception as error:
            return self._failed(
                task, _error_detail(error, "ANALYSIS_FAILED", "Code analysis failed")
            )
        if analysis.status == "failed":
            return self._failed(
                task,
                ErrorDetail(code="ANALYSIS_FAILED", message="Code analysis failed"),
                analysis.diagnostics,
            )

        try:
            async with asyncio.timeout(self.reviewer_timeout) as deadline:
                result = await self.reviewer.review(
                    task.id, pr.model_copy(deep=True), analysis.model_copy(deep=True)
                )
            if deadline.expired():
                raise TimeoutError
        except TimeoutError:
            return self._degraded(
                task,
                analysis,
                ErrorDetail(code="REVIEWER_TIMEOUT", message="Reviewer timed out", retryable=True),
            )
        except Exception as error:
            return self._degraded(
                task, analysis, _error_detail(error, "REVIEWER_FAILED", "Reviewer failed")
            )

        try:
            if not isinstance(result, ReviewReport):
                raise TypeError("Reviewer must return ReviewReport")
            report = ReviewReport.model_validate(result.model_dump(warnings=False))
            if (report.task_id, report.base_sha, report.head_sha, report.is_mock) != (
                task.id,
                task.base_sha,
                task.head_sha,
                task.is_mock,
            ):
                raise ValueError("Reviewer returned a mismatched report")
        except (TypeError, ValueError):
            return self._degraded(
                task,
                analysis,
                ErrorDetail(
                    code="REVIEWER_INVALID_RESPONSE", message="Reviewer returned invalid data"
                ),
            )

        if report.status == "failed":
            assert report.error is not None
            return self._degraded(task, analysis, report.error, report.diagnostics)
        if analysis.status == "partial":
            diagnostics = list(report.diagnostics)
            diagnostics.extend(item for item in analysis.diagnostics if item not in diagnostics)
            diagnostics.append(
                Diagnostic(code="ANALYSIS_PARTIAL", message="Code analysis was incomplete.")
            )
            return report.model_copy(update={"status": "degraded", "diagnostics": diagnostics})
        return report

    @staticmethod
    def _failed(
        task: ReviewTask, error: ErrorDetail, diagnostics: list[Diagnostic] | None = None
    ) -> ReviewReport:
        return ReviewReport(
            task_id=task.id,
            base_sha=task.base_sha,
            head_sha=task.head_sha,
            status="failed",
            summary="Code analysis did not complete.",
            error=error,
            is_mock=task.is_mock,
            diagnostics=diagnostics or [],
        )

    @staticmethod
    def _degraded(
        task: ReviewTask,
        analysis: AnalysisResult,
        error: ErrorDetail,
        reviewer_diagnostics: list[Diagnostic] | None = None,
    ) -> ReviewReport:
        diagnostics = [*analysis.diagnostics, *(reviewer_diagnostics or [])]
        diagnostics.append(Diagnostic(code=error.code, message=error.message))
        return ReviewReport(
            task_id=task.id,
            base_sha=task.base_sha,
            head_sha=task.head_sha,
            status="degraded",
            summary="Review incomplete. Available static findings were retained.",
            findings=analysis.findings,
            diagnostics=diagnostics,
            error=error,
            is_mock=task.is_mock,
        )
