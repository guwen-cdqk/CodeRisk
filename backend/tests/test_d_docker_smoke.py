"""Exercise the Compose probe against the real SQLite adapter without Docker.

HTTP and the docker executable are stubbed here; container execution is CI-only.
"""

import json
import runpy
import subprocess
import sys
from pathlib import Path


def test_compose_probe_sqlite_write_and_restore(tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[2] / "scripts" / "docker_smoke.py"
    namespace = runpy.run_path(str(script))
    main = namespace["main"]
    calls = []
    fixture = json.loads(
        (Path(__file__).parent / "fixtures" / "review_example.json").read_text("utf-8")
    )

    def query(path):
        if path == "/":
            return '<div id="root"></div>'
        if path == "/health":
            return json.dumps({"mode": "mock"})
        if path.startswith("/api/v1/tasks?"):
            return json.dumps({"items": [fixture["task"]], "total": 1, "limit": 1, "offset": 0})
        return json.dumps(fixture["report"])

    def execute(command, check):
        assert command[:6] == ["docker", "compose", "exec", "-T", "backend", "python"]
        assert check
        # Run the exact in-container Python using local, isolated SQLite paths.
        calls.append(command)
        exec(compile(command[-1], "docker-probe", "exec"), {})
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setenv("CODERISK_REVIEW_DB", str(tmp_path / "reviews.sqlite3"))
    monkeypatch.setenv("CODERISK_GITHUB_WEBHOOK_DELIVERY_DB", str(tmp_path / "deliveries.sqlite3"))
    monkeypatch.setitem(main.__globals__, "query", query)
    monkeypatch.setattr(subprocess, "run", execute)
    for args in ([], [], ["--restored"]):
        monkeypatch.setattr(sys, "argv", [str(script), *args])
        main()
    assert len(calls) == 3
