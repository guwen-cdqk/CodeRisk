"""Dependency direction: implementations -> these ports + schemas, never each other."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from app.schemas.models import (
    AnalysisResult,
    CreateReviewRequest,
    PullRequestData,
    RetryTaskRequest,
    ReviewReport,
    ReviewTask,
    TaskList,
)


class PullRequestSource(Protocol):
    async def fetch_pull_request(self, repository: str, number: int) -> PullRequestData: ...


class SnapshotVerifier(Protocol):
    async def check_current_snapshot(self, pr: PullRequestData) -> None: ...


ReserveCommentWrite = Callable[[UUID, str | None, str | None], Awaitable[bool]]
PublicationClaim = Literal["claimed", "busy", "done"]
PublicationResult = Literal["not_requested", "published", "failed"]


@dataclass(frozen=True)
class PublicationIntent:
    task_id: UUID
    digest: str


class ReportPublisher(Protocol):
    async def publish_report(
        self,
        pr: PullRequestData,
        report: ReviewReport,
        *,
        reserve_write: ReserveCommentWrite | None = None,
    ) -> str:
        """先持久化写入意图，返回已确认的评论地址。

        写入可能成功但无法确认时，抛出 GITHUB_PUBLICATION_UNCERTAIN。
        """
        ...

    async def reconcile_publication(self, pr: PullRequestData, digest: str) -> str | None: ...


class GitHubGateway(PullRequestSource, ReportPublisher, SnapshotVerifier, Protocol):
    pass


class CodeAnalyzer(Protocol):
    def analyze(self, pr: PullRequestData) -> AnalysisResult: ...


class AIReviewer(Protocol):
    async def review(
        self, task_id: UUID, pr: PullRequestData, analysis: AnalysisResult
    ) -> ReviewReport: ...


class ReviewRepository(Protocol):
    async def create_if_absent(
        self, task: ReviewTask, pr: PullRequestData
    ) -> tuple[ReviewTask, bool]:
        """Atomically persist the queued task and snapshot; return task, created."""
        ...

    async def get_task(self, task_id: UUID) -> ReviewTask | None: ...

    async def list_tasks(self, limit: int, offset: int) -> TaskList: ...

    async def find_snapshot(
        self, repository: str, pr_number: int, base_sha: str, head_sha: str
    ) -> ReviewTask | None: ...

    async def get_snapshot(self, task_id: UUID) -> PullRequestData | None: ...

    async def claim(
        self, task_id: UUID, *, attempt: int | None = None
    ) -> tuple[ReviewTask, PullRequestData] | None:
        """Atomically claim a queued task and return its fixed snapshot."""
        ...

    async def finish(self, report: ReviewReport) -> None:
        """Persist the report and matching terminal state for a running task atomically."""
        ...

    async def get_report(self, task_id: UUID) -> ReviewReport | None: ...

    async def retry_review(self, task_id: UUID, expected_attempt: int) -> ReviewTask: ...

    async def get_publication_intent(self, task: ReviewTask) -> PublicationIntent | None: ...

    async def retry_publication(
        self,
        task_id: UUID,
        attempt: int,
        publication_attempt: int,
        *,
        reconciliation_only: bool = False,
    ) -> tuple[ReviewTask, ReviewReport, PublicationIntent | None]: ...

    async def confirm_publication(
        self, task_id: UUID, intent: PublicationIntent, comment_url: str
    ) -> None: ...

    async def claim_publication(
        self, task_id: UUID, *, fail_if_busy: bool = False, attempt: int | None = None
    ) -> PublicationClaim:
        """按 PR 独占认领已保存的报告，并提交 pending 状态。"""
        ...

    async def reserve_comment_write(
        self, task_id: UUID, observed_digest: str | None, desired_digest: str | None
    ) -> bool:
        """核实已有写入意图后，持久化本次写入意图。"""
        ...

    async def finish_publication(
        self,
        task_id: UUID,
        status: PublicationResult,
        *,
        error_code: str | None = None,
        comment_url: str | None = None,
        clear_intent: bool = False,
    ) -> None:
        """只提交发布结果并释放认领，不改动审查结果。"""
        ...


class ReviewCoordinator(Protocol):
    async def submit(self, request: CreateReviewRequest) -> ReviewTask: ...

    async def retry(self, task_id: UUID, request: RetryTaskRequest) -> ReviewTask: ...

    async def run(self, task_id: UUID) -> None: ...
