import asyncio
import json
import sqlite3
from contextlib import closing
from multiprocessing import get_context
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.errors import ModuleError
from app.db.sqlite import SQLiteReviewRepository
from app.schemas.models import PullRequestData, ReviewReport, ReviewTask, TaskStatus

FIXTURE = Path(__file__).parent / "fixtures" / "review_example.json"


@pytest.fixture
def snapshot():
    return PullRequestData.model_validate(json.loads(FIXTURE.read_text("utf-8"))["pull_request"])


def queued(pr):
    return ReviewTask(
        id=uuid4(),
        repository=pr.repository,
        pr_number=pr.number,
        base_sha=pr.base_sha,
        head_sha=pr.head_sha,
        status=TaskStatus.QUEUED,
    )


def completed(task, **changes):
    return ReviewReport(
        task_id=task.id,
        base_sha=task.base_sha,
        head_sha=task.head_sha,
        status="completed",
        summary="Synthetic report",
    ).model_copy(update=changes)


def test_atomic_concurrent_create_persists_first_snapshot_and_pages(tmp_path, snapshot):
    path = tmp_path / "reviews.sqlite3"

    async def verify():
        stores = [SQLiteReviewRepository(path) for _ in range(8)]
        variants = [
            snapshot.model_copy(update={"title": f"Snapshot {i}", "repository": "DEMO/CodeRisk"})
            for i in range(len(stores))
        ]
        outcomes = await asyncio.gather(
            *(
                store.create_if_absent(queued(pr), pr)
                for store, pr in zip(stores, variants, strict=True)
            )
        )
        (winner,) = [index for index, (_, created) in enumerate(outcomes) if created]
        task = outcomes[winner][0]
        assert all(candidate == task for candidate, _ in outcomes)
        store = SQLiteReviewRepository(path)
        assert await store.get_snapshot(task.id) == variants[winner]
        assert (
            await store.find_snapshot(
                "demo/coderisk", snapshot.number, snapshot.base_sha, snapshot.head_sha
            )
            == task
        )

        base_changed = snapshot.model_copy(update={"base_sha": "c" * 40})
        head_changed = snapshot.model_copy(update={"head_sha": "d" * 40})
        newer = []
        for pr in (base_changed, head_changed):
            distinct, created = await store.create_if_absent(queued(pr), pr)
            assert created
            newer.append(distinct.id)
        first = await store.list_tasks(2, 0)
        second = await store.list_tasks(2, 2)
        assert [item.id for item in first.items] == newer[::-1]
        assert [item.id for item in second.items] == [task.id]
        assert (first.total, second.total, second.limit, second.offset) == (3, 3, 2, 2)
        assert (await store.list_tasks(1, 2**63 - 1)).items == []

    asyncio.run(verify())


def _read_in_fresh_process(path, task_id, sender):
    async def read():
        repository = SQLiteReviewRepository(path)
        task = await repository.get_task(task_id)
        report = await repository.get_report(task_id)
        snapshot = await repository.get_snapshot(task_id)
        sender.send((task.status, report.base_sha, snapshot.head_sha))

    with sender:
        asyncio.run(read())


def test_claim_and_finish_survive_repository_restart(tmp_path, snapshot):
    path = tmp_path / "reviews.sqlite3"
    store = SQLiteReviewRepository(path)
    task = queued(snapshot)
    asyncio.run(store.create_if_absent(task, snapshot))

    async def claim():
        other = SQLiteReviewRepository(path)
        results = await asyncio.gather(store.claim(task.id), other.claim(task.id))
        running, saved = next(result for result in results if result is not None)
        assert results.count(None) == 1
        assert running.status == TaskStatus.RUNNING and saved == snapshot
        assert await other.get_report(task.id) is None
        with pytest.raises(ModuleError, match="Report does not match task"):
            await other.finish(completed(task, base_sha="c" * 40))
        assert await store.get_task(task.id) == running
        await store.finish(completed(task))

    asyncio.run(claim())

    async def read_after_restart():
        restarted = SQLiteReviewRepository(path)
        assert (await restarted.get_task(task.id)).status == TaskStatus.COMPLETED
        assert (await restarted.get_report(task.id)).base_sha == snapshot.base_sha
        assert await restarted.get_snapshot(task.id) == snapshot
        assert await restarted.claim(task.id) is None
        with pytest.raises(ModuleError, match="Task is not running"):
            await restarted.finish(completed(task))

    asyncio.run(read_after_restart())

    context = get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_read_in_fresh_process, args=(path, task.id, sender))
    with receiver, sender:
        process.start()
        try:
            assert receiver.poll(15)
            assert receiver.recv() == (TaskStatus.COMPLETED, snapshot.base_sha, snapshot.head_sha)
        finally:
            process.join(5)
            if process.is_alive():
                process.terminate()
                process.join(5)
    assert process.exitcode == 0


@pytest.mark.parametrize("stage", ["create", "finish"])
def test_locked_reader_forces_commit_failure_and_rollback(tmp_path, snapshot, stage):
    path = tmp_path / "reviews.sqlite3"
    store = SQLiteReviewRepository(path)

    async def verify():
        task = queued(snapshot)
        await store.list_tasks(1, 0)
        if stage == "finish":
            await store.create_if_absent(task, snapshot)
            assert await store.claim(task.id) is not None
        # A rollback-journal reader permits BEGIN IMMEDIATE and the update, but blocks COMMIT.
        with closing(sqlite3.connect(path, isolation_level=None)) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM review_tasks").fetchone()
            with pytest.raises(ModuleError) as failure:
                if stage == "create":
                    await store.create_if_absent(task, snapshot)
                else:
                    await store.finish(completed(task))
            assert failure.value.code == "REVIEW_STORE_UNAVAILABLE"
        if stage == "create":
            assert await store.get_task(task.id) is None
            assert await store.get_snapshot(task.id) is None
            assert (await store.create_if_absent(task, snapshot))[1]
        else:
            assert (await store.get_task(task.id)).status == TaskStatus.RUNNING
            assert await store.get_report(task.id) is None
            await store.finish(completed(task))
            assert (await store.get_task(task.id)).status == TaskStatus.COMPLETED

    asyncio.run(verify())


@pytest.mark.parametrize("corruption", ["snapshot_json", "task_json", "report_json"])
def test_bad_stored_data_is_sanitized_and_never_used(tmp_path, snapshot, corruption):
    path = tmp_path / "reviews.sqlite3"
    store = SQLiteReviewRepository(path)

    async def verify():
        task = queued(snapshot)
        await store.create_if_absent(task, snapshot)
        if corruption == "report_json":
            await store.claim(task.id)
            await store.finish(completed(task))
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(f"UPDATE review_tasks SET {corruption} = ?", ("not JSON (private text)",))
        with pytest.raises(ModuleError) as failure:
            if corruption == "snapshot_json":
                await store.claim(task.id)
            elif corruption == "task_json":
                await store.get_task(task.id)
            else:
                await store.get_report(task.id)
        assert failure.value.code == "REVIEW_STORE_INVALID_DATA"
        assert "private text" not in str(failure.value)
        if corruption == "snapshot_json":
            assert (await store.get_task(task.id)).status == TaskStatus.QUEUED

    asyncio.run(verify())


@pytest.mark.parametrize("path", [":memory:", "file:volatile?mode=memory"])
def test_repository_rejects_nonpersistent_paths(path):
    store = SQLiteReviewRepository(Path(path))
    with pytest.raises(ModuleError) as failure:
        asyncio.run(store.list_tasks(1, 0))
    assert failure.value.code == "REVIEW_STORE_NOT_CONFIGURED"


@pytest.mark.parametrize(("limit", "offset"), [(0, 0), (101, 0), (1, -1), (1, 2**63)])
def test_repository_validates_pagination(tmp_path, limit, offset):
    store = SQLiteReviewRepository(tmp_path / "reviews.sqlite3")
    with pytest.raises(ModuleError) as failure:
        asyncio.run(store.list_tasks(limit, offset))
    assert failure.value.status_code == 422
