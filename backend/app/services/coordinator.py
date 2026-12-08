"""Durable review admission and in-process execution."""

import asyncio
import logging
from uuid import UUID, uuid4

from anyio import CancelScope, to_thread

from app.core.errors import ModuleError
from app.schemas.models import (
    AnalysisResult,
    CreateReviewRequest,
    Diagnostic,
    ErrorDetail,
    PullRequestData,
    ReviewReport,
    ReviewTask,
    TaskStatus,
)
from app.services.contracts import (
    AIReviewer,
    CodeAnalyzer,
    PullRequestSource,
    ReportPublisher,
    ReviewRepository,
)
from app.services.webhook_events import WebhookSnapshot

logger = logging.getLogger(__name__)
PUBLICATION_LOCK_WAIT = 50.0
PUBLICATION_SKIPPED = frozenset({"STALE_SNAPSHOT", "PR_NOT_PUBLISHABLE"})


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
    ) -> None:
        self.gateway = gateway
        self.analyzer = analyzer
        self.reviewer = reviewer
        self.repository = repository
        self.reviewer_is_mock = reviewer_is_mock
        self.reviewer_timeout = reviewer_timeout
        self.publisher = publisher
        self._running = asyncio.Semaphore(1)
        self._scheduled: set[asyncio.Task[None]] = set()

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
        # Pair a successful commit with scheduling even if the request scope is cancelled.
        with CancelScope(shield=True):
            task, created = await self.repository.create_if_absent(task, pr)
            if created:
                worker = asyncio.create_task(self.run(task.id), name=str(task.id))
                self._scheduled.add(worker)
                worker.add_done_callback(self._worker_done)
        return task

    def _worker_done(self, worker: asyncio.Task[None]) -> None:
        self._scheduled.discard(worker)
        if not worker.cancelled() and (error := worker.exception()) is not None:
            logger.error(
                "Review worker failed task_id=%s error_type=%s",
                worker.get_name(),
                type(error).__name__,
            )

    async def close(self) -> None:
        workers = tuple(self._scheduled)
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)

    async def run(self, task_id: UUID) -> None:
        analyzer = self.analyzer
        if analyzer is None:
            raise ModuleError("NOT_CONFIGURED", "Code analysis is not configured", status_code=503)
        async with self._running:
            claimed = await self.repository.claim(task_id)
            if claimed is None:
                return
            task, pr = claimed
            report = await self._review(task, pr, analyzer)
            await self.repository.finish(report)

        if self.publisher is not None and not report.is_mock and report.status != "failed":
            await self._publish(self.publisher, pr, report)

    async def _publish(
        self, publisher: ReportPublisher, pr: PullRequestData, report: ReviewReport
    ) -> None:
        task_id = report.task_id
        loop = asyncio.get_running_loop()
        deadline = loop.time() + PUBLICATION_LOCK_WAIT
        while True:
            claim = await self.repository.claim_publication(
                task_id, fail_if_busy=loop.time() >= deadline
            )
            if claim != "busy":
                break
            await asyncio.sleep(0.1)
        if claim != "claimed":
            return

        try:
            comment_url = await publisher.publish_report(
                pr, report, reserve_write=self.repository.reserve_comment_write
            )
        except ModuleError as error:
            await self.repository.finish_publication(
                task_id,
                "not_requested" if error.code in PUBLICATION_SKIPPED else "failed",
                error_code=error.code,
                clear_intent=error.code != "PUBLICATION_UNCONFIRMED",
            )
        except Exception:
            await self.repository.finish_publication(
                task_id, "failed", error_code="PUBLICATION_UNEXPECTED_ERROR"
            )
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
