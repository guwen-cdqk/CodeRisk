"""Loopback-only browser fixture: real A/B/C, offline GitHub/model transports."""

import argparse
import asyncio
from pathlib import Path

import httpx
import uvicorn
from p0_demo import static_review_upstream
from test_github_gateway import REPO
from test_retry_recovery import saved_report
from test_review_publication import OfflineComments, queue

from app.core.config import Settings
from app.db.sqlite import SQLiteReviewRepository
from app.integrations.github_comments import PublishingGitHubGateway
from app.main import create_app
from app.reviewers.ai_reviewer import AIReviewer
from app.reviewers.provider import ModelReply, ReviewDraft, ReviewerSettings


class OfflineModel:
    def __init__(self):
        self.calls = 0

    async def generate(self, request):
        self.calls += 1
        await asyncio.sleep(1)
        return ModelReply(
            ReviewDraft(summary="Offline browser fixture; human review required", findings=[]),
            "offline-browser",
            request.prompt_version,
            None,
        )


async def serve(database: Path, port: int):
    # Each invocation owns a fresh temporary DB; repeated local tests stay reproducible.
    import tempfile

    database = (
        Path(tempfile.mkdtemp(prefix="coderisk-retry-browser-", dir=database.parent))
        / database.name
    )
    settings = Settings(
        _env_file=None,
        mock_enabled=False,
        review_db=database,
        retry_token="offline-browser-operator",
        github_token=None,
        github_allowed_repositories={REPO},
        github_publish_enabled=True,
        github_webhook_secret="offline-browser-webhook",
        github_webhook_delivery_db=database.with_name(f"{database.stem}-deliveries.sqlite3"),
    )
    upstream = OfflineComments()
    source = static_review_upstream()
    for name in ("files", "pinned", "sources", "comparison"):
        setattr(upstream, name, getattr(source, name))
    upstream.metadata.update(source.metadata, state="open", draft=False)
    upstream.latest = upstream.metadata
    failures = 0

    async def respond(request):
        nonlocal failures
        # An identity-read failure precedes write intent: this is safe to retry.
        if request.url.path == "/user" and failures == 0:
            failures += 1
            return httpx.Response(503)
        return await upstream.respond(request)

    model = OfflineModel()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as client:
        gateway = PublishingGitHubGateway(client, allowed_repositories={REPO})
        store = SQLiteReviewRepository(database)
        existing = await store.list_tasks(20, 0)
        if not existing.items:
            snapshot = await gateway.fetch_pull_request(REPO, 1)
            task = await queue(store, snapshot)
            await store.claim(task.id)
            await store.finish(saved_report(task, "degraded"))
        app = create_app(
            settings,
            gateway=gateway,
            reviewer=AIReviewer(model, ReviewerSettings(_env_file=None)),
        )

        @app.get("/test-metrics")
        async def metrics():
            return {"model_calls": model.calls, "writes": len(upstream.writes)}

        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, access_log=False))
        await server.serve()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8001)
    args = parser.parse_args()
    asyncio.run(serve(args.db, args.port))
