"""Persistent review tasks and their immutable snapshots."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import UUID

from anyio import to_thread
from pydantic import ValidationError

from app.core.errors import ModuleError
from app.schemas.models import (
    SQLITE_MAX_INTEGER,
    PullRequestData,
    ReviewReport,
    ReviewTask,
    TaskList,
    TaskStatus,
)

CREATE_TASKS = """
CREATE TABLE IF NOT EXISTS review_tasks (
    sequence INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL UNIQUE,
    repository TEXT NOT NULL COLLATE NOCASE,
    pr_number INTEGER NOT NULL,
    base_sha TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'degraded', 'failed')),
    task_json TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    report_json TEXT,
    UNIQUE (repository, pr_number, base_sha, head_sha),
    CHECK ((status IN ('queued', 'running')) = (report_json IS NULL))
)
"""
TASK_COLUMNS = "task_id, repository, pr_number, base_sha, head_sha, status, task_json"


def _snapshot_key(pr: PullRequestData) -> tuple[str, int, str, str]:
    return pr.repository.lower(), pr.number, pr.base_sha, pr.head_sha


def _task_key(task: ReviewTask) -> tuple[str, int, str, str]:
    return task.repository.lower(), task.pr_number, task.base_sha, task.head_sha


def _corrupt_data() -> ModuleError:
    return ModuleError(
        "REVIEW_STORE_INVALID_DATA", "Stored review data is invalid", status_code=503
    )


def _read_task(row: sqlite3.Row) -> ReviewTask:
    task = ReviewTask.model_validate_json(row["task_json"])
    if (str(task.id), *_task_key(task), task.status) != (
        row["task_id"],
        row["repository"],
        row["pr_number"],
        row["base_sha"],
        row["head_sha"],
        row["status"],
    ):
        raise _corrupt_data()
    return task


def _read_snapshot(row: sqlite3.Row, task: ReviewTask) -> PullRequestData:
    pr = PullRequestData.model_validate_json(row["snapshot_json"])
    if _snapshot_key(pr) != _task_key(task):
        raise _corrupt_data()
    return pr


def _report_matches(task: ReviewTask, report: ReviewReport) -> bool:
    return (report.task_id, report.base_sha, report.head_sha, report.is_mock) == (
        task.id,
        task.base_sha,
        task.head_sha,
        task.is_mock,
    )


class SQLiteReviewRepository:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        filename = str(self.path)
        if (
            filename == ":memory:"
            or self.path.drive.lower() == "file:"
            or filename.startswith("file:")
        ):
            raise ModuleError(
                "REVIEW_STORE_NOT_CONFIGURED",
                "Review storage requires a persistent file path",
                status_code=503,
            )
        try:
            with closing(sqlite3.connect(self.path, timeout=2, isolation_level=None)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA synchronous = FULL")
                db.execute(CREATE_TASKS)
                with db:
                    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    yield db
        except ValidationError:
            raise _corrupt_data() from None
        except sqlite3.Error:
            raise ModuleError(
                "REVIEW_STORE_UNAVAILABLE",
                "Review storage is unavailable",
                status_code=503,
                retryable=True,
            ) from None

    async def create_if_absent(
        self, task: ReviewTask, pr: PullRequestData
    ) -> tuple[ReviewTask, bool]:
        return await to_thread.run_sync(self._create_if_absent, task, pr)

    def _create_if_absent(self, task: ReviewTask, pr: PullRequestData) -> tuple[ReviewTask, bool]:
        key = _snapshot_key(pr)
        if task.status != TaskStatus.QUEUED or task.error is not None or _task_key(task) != key:
            raise ValueError("Expected a queued task matching the snapshot")
        with self._transaction(write=True) as db:
            cursor = db.execute(
                """
                INSERT INTO review_tasks (
                    task_id, repository, pr_number, base_sha, head_sha, status,
                    task_json, snapshot_json
                )
                VALUES (?, ?, ?, ?, ?, 'queued', ?, ?)
                ON CONFLICT (repository, pr_number, base_sha, head_sha) DO NOTHING
                """,
                (str(task.id), *key, task.model_dump_json(), pr.model_dump_json()),
            )
            if cursor.rowcount == 1:
                return task, True
            existing = self._find_snapshot(db, *key)
            if existing is None:
                raise _corrupt_data()
            return _read_task(existing), False

    @staticmethod
    def _find_snapshot(
        db: sqlite3.Connection, repository: str, pr_number: int, base_sha: str, head_sha: str
    ) -> sqlite3.Row | None:
        return db.execute(
            f"""
            SELECT {TASK_COLUMNS} FROM review_tasks
            WHERE repository = ? AND pr_number = ? AND base_sha = ? AND head_sha = ?
            """,
            (repository, pr_number, base_sha, head_sha),
        ).fetchone()

    async def find_snapshot(
        self, repository: str, pr_number: int, base_sha: str, head_sha: str
    ) -> ReviewTask | None:
        return await to_thread.run_sync(self._find_task, repository, pr_number, base_sha, head_sha)

    def _find_task(
        self, repository: str, pr_number: int, base_sha: str, head_sha: str
    ) -> ReviewTask | None:
        with self._transaction() as db:
            row = self._find_snapshot(db, repository, pr_number, base_sha, head_sha)
            return _read_task(row) if row is not None else None

    @staticmethod
    def _by_id(
        db: sqlite3.Connection, task_id: UUID, columns: str = TASK_COLUMNS
    ) -> sqlite3.Row | None:
        return db.execute(
            f"SELECT {columns} FROM review_tasks WHERE task_id = ?", (str(task_id),)
        ).fetchone()

    async def get_task(self, task_id: UUID) -> ReviewTask | None:
        return await to_thread.run_sync(self._get_task, task_id)

    def _get_task(self, task_id: UUID) -> ReviewTask | None:
        with self._transaction() as db:
            row = self._by_id(db, task_id)
            return _read_task(row) if row is not None else None

    async def get_snapshot(self, task_id: UUID) -> PullRequestData | None:
        return await to_thread.run_sync(self._get_snapshot, task_id)

    def _get_snapshot(self, task_id: UUID) -> PullRequestData | None:
        with self._transaction() as db:
            row = self._by_id(db, task_id, f"{TASK_COLUMNS}, snapshot_json")
            return _read_snapshot(row, _read_task(row)) if row is not None else None

    async def list_tasks(self, limit: int, offset: int) -> TaskList:
        if not (1 <= limit <= 100 and 0 <= offset <= SQLITE_MAX_INTEGER):
            raise ModuleError("VALIDATION_ERROR", "Invalid pagination", status_code=422)
        return await to_thread.run_sync(self._list_tasks, limit, offset)

    def _list_tasks(self, limit: int, offset: int) -> TaskList:
        with self._transaction() as db:
            total = db.execute("SELECT COUNT(*) FROM review_tasks").fetchone()[0]
            rows = db.execute(
                f"SELECT {TASK_COLUMNS} FROM review_tasks ORDER BY sequence DESC LIMIT ? OFFSET ?",
                (limit, offset),
            )
            return TaskList(
                items=[_read_task(row) for row in rows], total=total, limit=limit, offset=offset
            )

    async def claim(self, task_id: UUID) -> tuple[ReviewTask, PullRequestData] | None:
        return await to_thread.run_sync(self._claim, task_id)

    def _claim(self, task_id: UUID) -> tuple[ReviewTask, PullRequestData] | None:
        with self._transaction(write=True) as db:
            row = self._by_id(db, task_id, f"{TASK_COLUMNS}, snapshot_json")
            if row is None or row["status"] != TaskStatus.QUEUED:
                return None
            previous = _read_task(row)
            pr = _read_snapshot(row, previous)
            task = previous.model_copy(update={"status": TaskStatus.RUNNING})
            db.execute(
                "UPDATE review_tasks SET status = 'running', task_json = ? WHERE task_id = ?",
                (task.model_dump_json(), str(task_id)),
            )
            return task, pr

    async def finish(self, report: ReviewReport) -> None:
        await to_thread.run_sync(self._finish, report)

    def _finish(self, report: ReviewReport) -> None:
        with self._transaction(write=True) as db:
            row = self._by_id(db, report.task_id)
            if row is None or row["status"] != TaskStatus.RUNNING:
                raise ModuleError("TASK_NOT_RUNNING", "Task is not running", status_code=409)
            task = _read_task(row)
            report_json = report.model_dump_json()
            validated = ReviewReport.model_validate_json(report_json)
            if not _report_matches(task, validated):
                raise ModuleError("REPORT_MISMATCH", "Report does not match task", status_code=409)
            task = task.model_copy(
                update={"status": TaskStatus(validated.status), "error": validated.error}
            )
            db.execute(
                """
                UPDATE review_tasks SET status = ?, task_json = ?, report_json = ?
                WHERE task_id = ?
                """,
                (task.status, task.model_dump_json(), report_json, str(task.id)),
            )

    async def get_report(self, task_id: UUID) -> ReviewReport | None:
        return await to_thread.run_sync(self._get_report, task_id)

    def _get_report(self, task_id: UUID) -> ReviewReport | None:
        with self._transaction() as db:
            row = self._by_id(db, task_id, f"{TASK_COLUMNS}, report_json")
            if row is None or row["report_json"] is None:
                return None
            task = _read_task(row)
            report = ReviewReport.model_validate_json(row["report_json"])
            if not _report_matches(task, report) or (report.status, report.error) != (
                task.status,
                task.error,
            ):
                raise _corrupt_data()
            return report
