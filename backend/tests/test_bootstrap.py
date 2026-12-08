import json
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.bootstrap import RuntimeSettings, create_runtime_app
from app.core.config import Settings
from app.core.errors import ModuleError
from app.main import create_app
from app.reviewers.provider import QwenSettings, ReviewerSettings
from app.schemas.models import PullRequestData


def settings(tmp_path, **kwargs):
    return Settings(
        _env_file=None,
        github_token=None,
        review_db=tmp_path / "r.sqlite3",
        github_webhook_delivery_db=tmp_path / "d.sqlite3",
        **kwargs,
    )


@pytest.mark.parametrize("vendor", ["deepseek", "qwen"])
@pytest.mark.parametrize("status", [200, 429])
def test_runtime_composition_and_client_lifetime(tmp_path, monkeypatch, vendor, status):
    import app.bootstrap as bootstrap

    clients, requests = [], []
    original = httpx.AsyncClient

    def respond(request):
        requests.append(request)
        if status != 200:
            return httpx.Response(status, json={"error": "PRIVATE_BODY"})
        return httpx.Response(
            200,
            json={
                "model": "offline",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": json.dumps({"summary": "Candidate only", "findings": []}),
                        },
                    }
                ],
            },
        )

    def client_factory(**kwargs):
        client = original(transport=httpx.MockTransport(respond), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr("app.main.httpx.AsyncClient", client_factory)
    model = (ReviewerSettings if vendor == "deepseek" else QwenSettings)(
        _env_file=None,
        enabled=True,
        api_key="offline-test-key",
    )
    monkeypatch.setattr(
        bootstrap, "ReviewerSettings" if vendor == "deepseek" else "QwenSettings", lambda: model
    )
    fixture = Path(__file__).parent / "fixtures/review_example.json"
    pr = PullRequestData.model_validate(json.loads(fixture.read_text("utf-8"))["pull_request"])

    class Gateway:
        async def fetch_pull_request(self, repository, number):
            return pr.model_copy(deep=True)

    app = create_runtime_app(
        settings(tmp_path, mock_enabled=False),
        RuntimeSettings(_env_file=None, provider=vendor),
        gateway=Gateway(),
    )
    with TestClient(app) as client:
        assert client.get("/health").json()["mode"] == "real"
        task = client.post(
            "/api/v1/reviews", json={"repository": pr.repository, "pr_number": pr.number}
        )
        assert task.status_code == 202
        task_id = task.json()["id"]
        end = time.monotonic() + 5
        while time.monotonic() < end:
            response = client.get(f"/api/v1/tasks/{task_id}/report")
            if response.status_code == 200:
                break
            assert response.status_code == 409
            time.sleep(0.01)
        assert response.status_code == 200
        report = response.json()
        assert report["status"] == ("completed" if status == 200 else "degraded")
        assert not report["is_mock"] and report["findings"][0]["source"] == "static"
        assert "PRIVATE_BODY" not in response.text
        assert (
            len(requests) == 1 and requests[0].headers["authorization"] == "Bearer offline-test-key"
        )
        assert not clients[0].is_closed
    assert clients[0].is_closed and app.state.coordinator is None


def test_default_entry_stays_mock(tmp_path):
    with TestClient(
        create_runtime_app(settings(tmp_path, mock_enabled=True), RuntimeSettings(_env_file=None))
    ) as client:
        assert client.get("/health").json()["mode"] == "mock"
        assert (
            client.post(
                "/api/v1/reviews", json={"repository": "demo/coderisk", "pr_number": 1}
            ).status_code
            == 503
        )


@pytest.mark.parametrize(
    "case,code",
    [("mock", "LLM_INVALID_INPUT"), ("disabled", "LLM_DISABLED"), ("key", "LLM_NOT_CONFIGURED")],
)
def test_unready_configuration_fails_before_any_call(tmp_path, monkeypatch, case, code):
    import app.bootstrap as bootstrap

    monkeypatch.setattr(
        bootstrap,
        "ReviewerSettings",
        lambda: ReviewerSettings(
            _env_file=None,
            enabled=case != "disabled",
            api_key=None if case == "key" else "offline-key",
        ),
    )
    with pytest.raises(ModuleError) as error:
        create_runtime_app(
            settings(tmp_path, mock_enabled=case == "mock"),
            RuntimeSettings(_env_file=None, provider="deepseek"),
        )
    assert error.value.code == code


def test_conflicting_reviewer_injection_rejected(tmp_path):
    with pytest.raises(ValueError, match="either"):
        create_app(settings(tmp_path), reviewer=object(), reviewer_factory=lambda client: object())
