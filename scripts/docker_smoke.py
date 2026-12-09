"""Validate the local-only Compose baseline; never call real GitHub or models."""

import argparse
import json
import subprocess
import time
from urllib.request import urlopen


def query(path):
    deadline = time.monotonic() + 90
    while True:
        try:
            with urlopen(f"http://127.0.0.1:5173{path}", timeout=5) as response:
                return response.read().decode()
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--restored", action="store_true")
    args = parser.parse_args()
    assert '<div id="root">' in query("/"), "Static frontend did not load"
    assert json.loads(query("/health"))["mode"] == "mock"
    tasks = json.loads(query("/api/v1/tasks?limit=1&offset=0"))
    assert tasks["limit"] == 1 and tasks["offset"] == 0 and tasks["total"] >= 1
    task = tasks["items"][0]
    report = json.loads(query(f"/api/v1/tasks/{task['id']}/report"))
    assert report["task_id"] == task["id"] and report["is_mock"]

    # Exercise the REAL SQLite adapter in the volume, not the read-only Mock store.
    # This creates a separate synthetic task; it is not a real business review.
    seed = r"""
import asyncio
from uuid import UUID
from app.core.config import Settings
from app.db.sqlite import SQLiteReviewRepository
from app.schemas.models import PullRequestData, ReviewTask, ReviewReport
async def run():
    settings = Settings(_env_file=None)
    store = SQLiteReviewRepository(settings.review_db)
    task_id = UUID("d0000000-0000-4000-8000-000000000001")
    pr = PullRequestData(
        repository="demo/docker-smoke", number=1, title="Synthetic persistence check",
        base_ref="main", head_ref="test", base_sha="a"*40, head_sha="b"*40,
    )
    task = ReviewTask(
        id=task_id, repository=pr.repository, pr_number=1, base_sha=pr.base_sha,
        head_sha=pr.head_sha, status="queued", is_mock=True,
    )
    _, created = await store.create_if_absent(task, pr)
    if not created:
        assert await store.get_report(task_id) is not None
        return
    assert await store.claim(task_id) is not None
    report = ReviewReport(
        task_id=task_id, base_sha=pr.base_sha, head_sha=pr.head_sha,
        status="completed", summary="Synthetic persistence check", is_mock=True,
    )
    await store.finish(report)
    assert await store.get_report(task_id) is not None
asyncio.run(run())
"""
    restore = r"""
import asyncio
from uuid import UUID
from app.core.config import Settings
from app.db.sqlite import SQLiteReviewRepository
async def run():
    store = SQLiteReviewRepository(Settings(_env_file=None).review_db)
    task_id = UUID("d0000000-0000-4000-8000-000000000001")
    task = await store.get_task(task_id)
    report = await store.get_report(task_id)
    assert task is not None and task.status == "completed"
    assert report is not None and report.summary == "Synthetic persistence check"
asyncio.run(run())
"""
    subprocess.run(
        [
            "docker",
            "compose",
            "exec",
            "-T",
            "backend",
            "python",
            "-c",
            restore if args.restored else seed,
        ],
        check=True,
    )
    print(
        "PASS: static frontend, health/API proxy, Mock report, SQLite "
        + ("restart persistence" if args.restored else "write")
    )


if __name__ == "__main__":
    main()
