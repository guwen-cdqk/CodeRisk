"""用合成 GitHub 响应启动仅监听本机的 P0 演示服务。"""

import argparse
import asyncio
from pathlib import Path

import httpx
import uvicorn
from test_github_gateway import BASE, HEAD, REPO, FakeGitHub, blob, file_info

from app.core.config import Settings
from app.integrations.github import GitHubGateway
from app.main import create_app


def static_review_upstream():
    before, after = "def collect(items=None):", "def collect(items=[]):"
    body = "    return items\n"
    old, new = (f"{signature}\n{body}".encode() for signature in (before, after))
    patch = f"@@ -1,2 +1,2 @@\n-{before}\n+{after}\n {body}"
    return FakeGitHub(
        [file_info(path="src/collector.py", sha=blob(new), patch=patch)],
        sources={BASE: old, HEAD: new},
    )


async def serve(database: Path, port: int) -> None:
    settings = Settings(
        _env_file=None,
        mock_enabled=False,
        review_db=database,
        github_token=None,
        github_allowed_repositories={REPO},
        github_webhook_secret=None,
        github_webhook_delivery_db=database.with_name(f"{database.stem}-deliveries.sqlite3"),
    )
    transport = httpx.MockTransport(static_review_upstream())
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        gateway = GitHubGateway(client, allowed_repositories=settings.github_allowed_repositories)
        app = create_app(settings, gateway=gateway)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, access_log=False))
        await server.serve()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="用于演示的独立 SQLite 文件")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    asyncio.run(serve(args.db, args.port))
