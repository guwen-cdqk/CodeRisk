"""Persistent review tasks and their immutable snapshots."""

import asyncio
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Literal
from uuid import UUID

from anyio import to_thread
from pydantic import ValidationError

from app.core.async_work import finish_started
from app.core.errors import ModuleError
from app.db.execution_lock import execution_lock
from app.schemas.models import (
    SQLITE_MAX_INTEGER,
    Diagnostic,
    ErrorDetail,
    PullRequestData,
    ReviewReport,
    ReviewTask,
    TaskList,
    TaskStatus,
)
from app.services.contracts import PublicationClaim, PublicationIntent, PublicationResult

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
CREATE_PUBLICATIONS = """
CREATE TABLE IF NOT EXISTS review_publications (
    task_id TEXT PRIMARY KEY NOT NULL,
    repository TEXT NOT NULL COLLATE NOCASE,
    pr_number INTEGER NOT NULL,
    active INTEGER NOT NULL CHECK (active IN (0, 1)),
    write_digest TEXT,
    error_code TEXT,
    comment_url TEXT
)
"""
PUBLICATION_CLAIM_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS review_publication_claim
ON review_publications (repository, pr_number) WHERE active = 1
"""
PUBLICATION_INTENT_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS review_publication_intent
ON review_publications (repository, pr_number) WHERE write_digest IS NOT NULL
"""
CREATE_ATTEMPTS = """
CREATE TABLE IF NOT EXISTS review_attempts (
    task_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    report_json TEXT NOT NULL,
    PRIMARY KEY (task_id, attempt)
)
"""
TASK_COLUMNS = "task_id, repository, pr_number, base_sha, head_sha, status, task_json"
UNCERTAIN_PUBLICATION = "GITHUB_PUBLICATION_UNCERTAIN"
PUBLISHABLE_STATUSES = (TaskStatus.COMPLETED, TaskStatus.DEGRADED)


async def _write_transaction[Result](function, *args) -> Result:
    # 等 SQLite 提交或回滚后再交接执行锁。
    worker = asyncio.create_task(to_thread.run_sync(function, *args))
    return await finish_started(worker)


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE name = ? AND type = 'table'", (name,)
        ).fetchone()
        is not None
    )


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

    def execution_lock(self):
        return execution_lock(self.path)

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
        return await _write_transaction(self._create_if_absent, task, pr)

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

    async def claim(
        self, task_id: UUID, *, attempt: int | None = None
    ) -> tuple[ReviewTask, PullRequestData] | None:
        return await _write_transaction(self._claim, task_id, attempt)

    def _claim(
        self, task_id: UUID, attempt: int | None
    ) -> tuple[ReviewTask, PullRequestData] | None:
        with self._transaction(write=True) as db:
            row = self._by_id(db, task_id, f"{TASK_COLUMNS}, snapshot_json")
            if row is None or row["status"] != TaskStatus.QUEUED:
                return None
            previous = _read_task(row)
            if attempt is not None and previous.attempt != attempt:
                return None
            pr = _read_snapshot(row, previous)
            task = previous.model_copy(update={"status": TaskStatus.RUNNING})
            db.execute(
                "UPDATE review_tasks SET status = 'running', task_json = ? WHERE task_id = ?",
                (task.model_dump_json(), str(task_id)),
            )
            return task, pr

    async def finish(self, report: ReviewReport) -> None:
        await _write_transaction(self._finish, report)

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
            self._save_report(db, task, validated)

    @staticmethod
    def _save_report(db: sqlite3.Connection, task: ReviewTask, report: ReviewReport) -> None:
        finished = task.model_copy(
            update={"status": TaskStatus(report.status), "error": report.error}
        )
        db.execute(
            """
            UPDATE review_tasks SET status = ?, task_json = ?, report_json = ?
            WHERE task_id = ?
            """,
            (finished.status, finished.model_dump_json(), report.model_dump_json(), str(task.id)),
        )

    @staticmethod
    def _ensure_publications(db: sqlite3.Connection) -> None:
        db.execute(CREATE_PUBLICATIONS)
        db.execute(PUBLICATION_CLAIM_INDEX)
        db.execute(PUBLICATION_INTENT_INDEX)

    @staticmethod
    def _publication_row(db: sqlite3.Connection, task_id: UUID) -> sqlite3.Row | None:
        return db.execute(
            "SELECT * FROM review_publications WHERE task_id = ?", (str(task_id),)
        ).fetchone()

    @staticmethod
    def _retry_task(db: sqlite3.Connection, task_id: UUID) -> tuple[ReviewTask, sqlite3.Row]:
        row = SQLiteReviewRepository._by_id(db, task_id, f"{TASK_COLUMNS}, report_json")
        if row is None:
            raise ModuleError("TASK_NOT_FOUND", "Task not found", status_code=404)
        return _read_task(row), row

    async def recover_interrupted(self) -> None:
        """在应用持有执行锁时回收上一进程遗留的任务。"""
        await _write_transaction(self._recover_interrupted)

    def _recover_interrupted(self) -> None:
        with self._transaction(write=True) as db:
            rows = db.execute(
                f"SELECT {TASK_COLUMNS} FROM review_tasks WHERE status IN ('queued', 'running')"
            )
            for row in rows.fetchall():
                task = _read_task(row)
                error = ErrorDetail(
                    code="INTERRUPTED", message="Review was interrupted", retryable=True
                )
                report = ReviewReport(
                    task_id=task.id,
                    base_sha=task.base_sha,
                    head_sha=task.head_sha,
                    status="failed",
                    summary=error.message,
                    is_mock=task.is_mock,
                    error=error,
                    diagnostics=[Diagnostic(code=error.code, message=error.message)],
                )
                self._save_report(db, task, report)

            self._ensure_publications(db)
            active = db.execute(
                """
                SELECT task_id, write_digest FROM review_publications WHERE active = 1
                """
            ).fetchall()
            for entry in active:
                task, row = self._retry_task(db, UUID(entry["task_id"]))
                if task.publication_status != "pending" or row["report_json"] is None:
                    raise _corrupt_data()
                code = UNCERTAIN_PUBLICATION if entry["write_digest"] else "PUBLICATION_INTERRUPTED"
                db.execute(
                    "UPDATE review_publications SET active = 0, error_code = ? WHERE task_id = ?",
                    (code, str(task.id)),
                )
                self._set_publication_status(db, task, "failed", code)

    async def retry_review(self, task_id: UUID, expected_attempt: int) -> ReviewTask:
        return await _write_transaction(self._retry_review, task_id, expected_attempt)

    def _retry_review(self, task_id: UUID, expected_attempt: int) -> ReviewTask:
        with self._transaction(write=True) as db:
            task, row = self._retry_task(db, task_id)
            if (
                task.attempt != expected_attempt
                or task.status not in (TaskStatus.FAILED, TaskStatus.DEGRADED)
                or task.publication_status == "pending"
            ):
                raise ModuleError("RETRY_CONFLICT", "Review cannot be retried now", status_code=409)
            self._ensure_publications(db)
            publication = self._publication_row(db, task_id)
            if publication is not None and (publication["active"] or publication["write_digest"]):
                raise ModuleError(
                    "PUBLICATION_RECONCILIATION_REQUIRED",
                    "Resolve the previous comment write before retrying the review",
                    status_code=409,
                )
            self._read_report(row, task)
            db.execute(CREATE_ATTEMPTS)
            db.execute(
                "INSERT INTO review_attempts (task_id, attempt, report_json) VALUES (?, ?, ?)",
                (str(task.id), task.attempt, row["report_json"]),
            )
            db.execute("DELETE FROM review_publications WHERE task_id = ?", (str(task.id),))
            queued = task.model_copy(
                update={
                    "attempt": task.attempt + 1,
                    "status": TaskStatus.QUEUED,
                    "error": None,
                    "publication_status": "not_requested",
                    "publication_error_code": None,
                }
            )
            db.execute(
                """
                UPDATE review_tasks SET status = 'queued', task_json = ?, report_json = NULL
                WHERE task_id = ?
                """,
                (queued.model_dump_json(), str(task.id)),
            )
            return queued

    async def get_publication_intent(self, task: ReviewTask) -> PublicationIntent | None:
        return await to_thread.run_sync(self._get_publication_intent, task)

    def _get_publication_intent(self, task: ReviewTask) -> PublicationIntent | None:
        with self._transaction() as db:
            if not _table_exists(db, "review_publications"):
                return None
            return self._intent(db, task.repository, task.pr_number)

    @staticmethod
    def _intent(
        db: sqlite3.Connection, repository: str, pr_number: int
    ) -> PublicationIntent | None:
        row = db.execute(
            """
            SELECT task_id, write_digest FROM review_publications
            WHERE repository = ? AND pr_number = ? AND write_digest IS NOT NULL
            """,
            (repository, pr_number),
        ).fetchone()
        return PublicationIntent(UUID(row["task_id"]), row["write_digest"]) if row else None

    async def retry_publication(
        self,
        task_id: UUID,
        attempt: int,
        publication_attempt: int,
        *,
        reconciliation_only: bool = False,
    ) -> tuple[ReviewTask, ReviewReport, PublicationIntent | None]:
        return await _write_transaction(
            self._retry_publication, task_id, attempt, publication_attempt, reconciliation_only
        )

    def _retry_publication(
        self,
        task_id: UUID,
        attempt: int,
        publication_attempt: int,
        reconciliation_only: bool,
    ) -> tuple[ReviewTask, ReviewReport, PublicationIntent | None]:
        with self._transaction(write=True) as db:
            task, row = self._retry_task(db, task_id)
            if (
                task.attempt != attempt
                or task.publication_attempt != publication_attempt
                or task.status not in PUBLISHABLE_STATUSES
                or task.is_mock
                or task.publication_status != "failed"
            ):
                raise ModuleError(
                    "RETRY_CONFLICT", "Publication cannot be retried now", status_code=409
                )
            self._ensure_publications(db)
            publication = self._publication_row(db, task_id)
            if publication is None or publication["active"]:
                raise _corrupt_data()
            intent = self._intent(db, task.repository, task.pr_number)
            if intent is None and (
                reconciliation_only or publication["error_code"] == UNCERTAIN_PUBLICATION
            ):
                raise ModuleError(
                    "PUBLICATION_RECONCILIATION_REQUIRED",
                    "No comment evidence is available for reconciliation",
                    status_code=409,
                )
            if db.execute(
                """
                SELECT 1 FROM review_publications
                WHERE repository = ? AND pr_number = ? AND active = 1
                """,
                (publication["repository"], publication["pr_number"]),
            ).fetchone():
                raise ModuleError(
                    "PUBLICATION_BUSY", "Another publication is in progress", status_code=409
                )
            report = self._read_report(row, task)
            db.execute(
                "UPDATE review_publications SET active = 1 WHERE task_id = ?", (str(task.id),)
            )
            pending = self._set_publication_status(db, task, "pending")
            return pending, report, intent

    async def confirm_publication(
        self, task_id: UUID, intent: PublicationIntent, comment_url: str
    ) -> None:
        await _write_transaction(self._confirm_publication, task_id, intent, comment_url)

    def _confirm_publication(
        self, task_id: UUID, intent: PublicationIntent, comment_url: str
    ) -> None:
        with self._transaction(write=True) as db:
            task, _ = self._retry_task(db, task_id)
            request = self._publication_row(db, task_id)
            if (
                task.publication_status != "pending"
                or request is None
                or not request["active"]
                or self._intent(db, task.repository, task.pr_number) != intent
            ):
                raise ModuleError("PUBLICATION_NOT_CLAIMED", "Publication state changed")
            confirmed, row = self._retry_task(db, intent.task_id)
            self._read_report(row, confirmed)
            db.execute(
                """
                UPDATE review_publications SET active = 0, write_digest = NULL,
                    error_code = NULL, comment_url = ? WHERE task_id = ?
                """,
                (comment_url, str(confirmed.id)),
            )
            self._set_publication_status(db, confirmed, "published")
            if task_id != confirmed.id:
                code = "PUBLICATION_PREVIOUS_CONFIRMED"
                db.execute(
                    "UPDATE review_publications SET active = 0, error_code = ? WHERE task_id = ?",
                    (code, str(task_id)),
                )
                self._set_publication_status(db, task, "failed", code)

    async def get_attempt_report(self, task_id: UUID, attempt: int) -> ReviewReport | None:
        return await to_thread.run_sync(self._get_attempt_report, task_id, attempt)

    def _get_attempt_report(self, task_id: UUID, attempt: int) -> ReviewReport | None:
        with self._transaction() as db:
            task, row = self._retry_task(db, task_id)
            if attempt == task.attempt:
                return self._read_report(row, task) if row["report_json"] else None
            if attempt > task.attempt or not _table_exists(db, "review_attempts"):
                raise ModuleError("ATTEMPT_NOT_FOUND", "Review attempt not found", status_code=404)
            prior = db.execute(
                "SELECT report_json FROM review_attempts WHERE task_id = ? AND attempt = ?",
                (str(task_id), attempt),
            ).fetchone()
            if prior is None:
                raise ModuleError("ATTEMPT_NOT_FOUND", "Review attempt not found", status_code=404)
            report = ReviewReport.model_validate_json(prior["report_json"])
            if not _report_matches(task, report):
                raise _corrupt_data()
            return report

    async def claim_publication(
        self, task_id: UUID, *, fail_if_busy: bool = False, attempt: int | None = None
    ) -> PublicationClaim:
        return await _write_transaction(self._claim_publication, task_id, fail_if_busy, attempt)

    def _claim_publication(
        self, task_id: UUID, fail_if_busy: bool, attempt: int | None
    ) -> PublicationClaim:
        with self._transaction(write=True) as db:
            row = self._by_id(db, task_id)
            if row is None:
                return "done"
            task = _read_task(row)
            if (
                task.is_mock
                or task.status not in PUBLISHABLE_STATUSES
                or (attempt is not None and task.attempt != attempt)
                or task.publication_status != "not_requested"
            ):
                return "done"

            self._ensure_publications(db)
            key = (str(task.id), task.repository.lower(), task.pr_number)
            cursor = db.execute(
                """
                INSERT INTO review_publications (task_id, repository, pr_number, active)
                VALUES (?, ?, ?, 1) ON CONFLICT DO NOTHING
                """,
                key,
            )
            if cursor.rowcount:
                self._set_publication_status(db, task, "pending")
                return "claimed"
            if db.execute(
                "SELECT 1 FROM review_publications WHERE task_id = ?", (str(task_id),)
            ).fetchone():
                return "done"
            if not fail_if_busy:
                return "busy"
            db.execute(
                """
                INSERT INTO review_publications
                    (task_id, repository, pr_number, active, error_code)
                VALUES (?, ?, ?, 0, 'PUBLICATION_BUSY')
                """,
                key,
            )
            self._set_publication_status(db, task, "failed", "PUBLICATION_BUSY")
            return "done"

    @staticmethod
    def _set_publication_status(
        db: sqlite3.Connection,
        task: ReviewTask,
        status: PublicationResult | Literal["pending"],
        error_code: str | None = None,
    ) -> ReviewTask:
        updated = task.model_copy(
            update={
                "publication_status": status,
                "publication_error_code": error_code,
                "publication_attempt": task.publication_attempt + (status == "pending"),
            }
        )
        db.execute(
            "UPDATE review_tasks SET task_json = ? WHERE task_id = ?",
            (updated.model_dump_json(), str(task.id)),
        )
        return updated

    async def reserve_comment_write(
        self, task_id: UUID, observed_digest: str | None, desired_digest: str | None
    ) -> bool:
        return await _write_transaction(
            self._reserve_comment_write, task_id, observed_digest, desired_digest
        )

    def _reserve_comment_write(
        self, task_id: UUID, observed_digest: str | None, desired_digest: str | None
    ) -> bool:
        with self._transaction(write=True) as db:
            claim = db.execute(
                """
                SELECT repository, pr_number FROM review_publications
                WHERE task_id = ? AND active = 1
                """,
                (str(task_id),),
            ).fetchone()
            if claim is None:
                raise ModuleError("PUBLICATION_NOT_CLAIMED", "Publication is not claimed")
            intent = self._intent(db, claim["repository"], claim["pr_number"])
            if intent is not None:
                if intent.digest != observed_digest:
                    return False
                if intent.task_id != task_id:
                    confirmed, row = self._retry_task(db, intent.task_id)
                    self._read_report(row, confirmed)
                    self._set_publication_status(db, confirmed, "published")
                db.execute(
                    """
                    UPDATE review_publications SET write_digest = NULL, error_code = NULL
                    WHERE task_id = ?
                    """,
                    (str(intent.task_id),),
                )
            db.execute(
                "UPDATE review_publications SET write_digest = ? WHERE task_id = ?",
                (desired_digest, str(task_id)),
            )
            return True

    async def finish_publication(
        self,
        task_id: UUID,
        status: PublicationResult,
        *,
        error_code: str | None = None,
        comment_url: str | None = None,
        clear_intent: bool = False,
    ) -> None:
        await _write_transaction(
            self._finish_publication, task_id, status, error_code, comment_url, clear_intent
        )

    def _finish_publication(
        self,
        task_id: UUID,
        status: PublicationResult,
        error_code: str | None,
        comment_url: str | None,
        clear_intent: bool,
    ) -> None:
        with self._transaction(write=True) as db:
            row = self._by_id(db, task_id)
            if row is None:
                raise _corrupt_data()
            task = _read_task(row)
            if (
                error_code == UNCERTAIN_PUBLICATION
                and self._intent(db, task.repository, task.pr_number) is None
            ):
                # 写入前超时没有留下意图，允许重新校验后正常重试。
                error_code = "PUBLICATION_NOT_SENT"
            cursor = db.execute(
                """
                UPDATE review_publications SET active = 0, error_code = ?, comment_url = ?,
                    write_digest = CASE WHEN ? THEN NULL ELSE write_digest END
                WHERE task_id = ? AND active = 1
                """,
                (error_code, comment_url, clear_intent, str(task_id)),
            )
            if cursor.rowcount != 1 or task.publication_status != "pending":
                raise ModuleError("PUBLICATION_NOT_CLAIMED", "Publication is not claimed")
            self._set_publication_status(db, task, status, error_code)

    async def get_report(self, task_id: UUID) -> ReviewReport | None:
        return await to_thread.run_sync(self._get_report, task_id)

    def _get_report(self, task_id: UUID) -> ReviewReport | None:
        with self._transaction() as db:
            row = self._by_id(db, task_id, f"{TASK_COLUMNS}, report_json")
            if row is None or row["report_json"] is None:
                return None
            return self._read_report(row, _read_task(row))

    @staticmethod
    def _read_report(row: sqlite3.Row, task: ReviewTask) -> ReviewReport:
        if row["report_json"] is None:
            raise _corrupt_data()
        report = ReviewReport.model_validate_json(row["report_json"])
        if not _report_matches(task, report) or (report.status, report.error) != (
            task.status,
            task.error,
        ):
            raise _corrupt_data()
        return report
