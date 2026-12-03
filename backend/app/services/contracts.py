"""Dependency direction: implementations -> these ports + schemas, never each other."""

from typing import Protocol
from uuid import UUID

from app.schemas.models import (
    AnalysisResult,
    CreateReviewRequest,
    PullRequestData,
    ReviewReport,
    ReviewTask,
    TaskList,
)


class PullRequestSource(Protocol):
    async def fetch_pull_request(self, repository: str, number: int) -> PullRequestData: ...


class GitHubGateway(PullRequestSource, Protocol):
    async def publish_report(self, pr: PullRequestData, report: ReviewReport) -> str:
        """Upsert a summary comment using the task and head marker; return its URL."""
        ...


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

    async def claim(self, task_id: UUID) -> tuple[ReviewTask, PullRequestData] | None:
        """Atomically claim a queued task and return its fixed snapshot."""
        ...

    async def finish(self, report: ReviewReport) -> None:
        """Persist the report and matching terminal state for a running task atomically."""
        ...

    async def get_report(self, task_id: UUID) -> ReviewReport | None: ...


class ReviewCoordinator(Protocol):
    async def submit(self, request: CreateReviewRequest) -> ReviewTask: ...

    async def run(self, task_id: UUID) -> None: ...
