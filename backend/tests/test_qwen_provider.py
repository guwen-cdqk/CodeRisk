"""Vendor compatibility tests with synthetic responses, not model quality measurements."""

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from app.core.errors import ModuleError
from app.reviewers.ai_reviewer import AIReviewer
from app.reviewers.deepseek import DeepSeekProvider
from app.reviewers.prompts import build_model_input
from app.reviewers.provider import QwenSettings, ReviewerSettings
from app.reviewers.qwen import ENDPOINT, QwenProvider
from app.schemas.models import AnalysisResult, PullRequestData


@pytest.fixture
def sample():
    value = json.loads((Path(__file__).parent / "fixtures/review_example.json").read_text("utf-8"))
    return (
        PullRequestData.model_validate(value["pull_request"]),
        AnalysisResult.model_validate(value["analysis"]),
    )


def settings(**kwargs):
    return QwenSettings(_env_file=None, **{"enabled": True, "api_key": "qwen-test-key", **kwargs})


def response(sample):
    return {
        "model": "qwen-flash",
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "summary": "Synthetic only",
                            "findings": [
                                item.model_dump(mode="json", exclude={"source", "rule_id"})
                                for item in sample[1].findings
                            ],
                        }
                    ),
                },
            }
        ],
    }


def generate(sample, handler, config=None):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await QwenProvider(client, config or settings()).generate(
                build_model_input(*sample)
            )

    return asyncio.run(run())


@pytest.mark.parametrize("workspace", [None, "workspace-test-123"])
def test_qwen_endpoint_and_vendor_parameters(sample, workspace):
    def handler(request):
        expected = (
            ENDPOINT
            if workspace is None
            else (
                f"https://{workspace}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions"
            )
        )
        assert str(request.url) == expected
        assert request.headers["authorization"] == "Bearer qwen-test-key"
        body = json.loads(request.content)
        assert body["enable_thinking"] is False and "thinking" not in body
        assert body["response_format"] == {"type": "json_object"}
        assert body["stream"] is False and "tools" not in body
        assert body["model"] == "qwen-flash" and body["max_tokens"] == 4096
        assert body["temperature"] == 0
        return httpx.Response(200, json=response(sample))

    reply = generate(sample, handler, settings(workspace_id=workspace))
    assert reply.model == "qwen-flash" and reply.usage.total_tokens == 15


@pytest.mark.parametrize(
    "status,code",
    [
        (401, "LLM_AUTH_FAILED"),
        (402, "LLM_BALANCE_EXHAUSTED"),
        (429, "LLM_RATE_LIMITED"),
        (503, "LLM_UNAVAILABLE"),
        (307, "LLM_REQUEST_REJECTED"),
    ],
)
def test_errors_do_not_leak_body_follow_redirects_or_retry(sample, status, code):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            status, text="PRIVATE_KEY", headers={"location": "https://untrusted.example"}
        )

    with pytest.raises(ModuleError) as caught:
        generate(sample, handler)
    assert caught.value.code == code and "PRIVATE_KEY" not in str(caught.value)
    assert len(calls) == 1


@pytest.mark.parametrize("case", ["json", "blank", "truncated", "schema", "tool", "usage"])
def test_invalid_outputs_are_rejected(sample, case):
    payload = response(sample)
    if case == "blank":
        payload["choices"][0]["message"]["content"] = "   "
    elif case == "truncated":
        payload["choices"][0]["finish_reason"] = "length"
    elif case == "schema":
        payload["choices"][0]["message"]["content"] = '{"summary":"x","findings":[],"safe":true}'
    elif case == "tool":
        payload["choices"][0]["message"]["tool_calls"] = [{"id": "x"}]
    elif case == "usage":
        payload["usage"]["total_tokens"] = -1

    def handler(request):
        return (
            httpx.Response(200, content=b"PRIVATE_INVALID_JSON")
            if case == "json"
            else httpx.Response(200, json=payload)
        )

    with pytest.raises(ModuleError) as caught:
        generate(sample, handler)
    assert caught.value.code == (
        "LLM_OUTPUT_TRUNCATED" if case == "truncated" else "LLM_INVALID_RESPONSE"
    )


@pytest.mark.parametrize("case", ["deadline", "network", "cancel"])
def test_qwen_deadline_transport_and_cancellation(sample, case):
    async def handler(request):
        if case == "network":
            raise httpx.ConnectError("PRIVATE_KEY", request=request)
        if case == "cancel":
            raise asyncio.CancelledError
        await asyncio.sleep(1)
        return httpx.Response(200, json=response(sample))

    if case == "cancel":
        with pytest.raises(asyncio.CancelledError):
            generate(sample, handler)
    else:
        with pytest.raises(ModuleError) as caught:
            generate(sample, handler, settings(timeout_seconds=0.01))
        assert caught.value.code == ("LLM_TIMEOUT" if case == "deadline" else "LLM_UNAVAILABLE")


@pytest.mark.parametrize(
    "config,code",
    [
        (settings(enabled=False), "LLM_DISABLED"),
        (settings(api_key=None), "LLM_NOT_CONFIGURED"),
        (settings(max_input_chars=1000), "LLM_INVALID_INPUT"),
    ],
)
def test_qwen_preflight_never_sends_request(sample, config, code):
    def forbidden(request):
        pytest.fail("No request should be made")

    with pytest.raises(ModuleError) as caught:
        generate(sample, forbidden, config)
    assert caught.value.code == code


def test_qwen_response_budget(sample):
    with pytest.raises(ModuleError) as caught:
        generate(
            sample,
            lambda request: httpx.Response(200, content=b"x" * 1025),
            settings(max_response_bytes=1024),
        )
    assert caught.value.code == "LLM_RESPONSE_TOO_LARGE"


@pytest.mark.parametrize("workspace", ["https://evil.example", "x.y", "../x", "x@evil"])
def test_workspace_cannot_supply_an_arbitrary_host(workspace):
    with pytest.raises(ValidationError):
        settings(workspace_id=workspace)


def test_credentials_and_settings_are_separate(monkeypatch):
    monkeypatch.setenv("CODERISK_LLM_API_KEY", "deepseek-private-key")
    monkeypatch.setenv("CODERISK_QWEN_API_KEY", "qwen-private-key")
    ds, qw = ReviewerSettings(_env_file=None), QwenSettings(_env_file=None)
    assert ds.api_key.get_secret_value() != qw.api_key.get_secret_value()
    assert "private-key" not in repr(ds) + repr(qw)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: None)) as client:
            with pytest.raises(ValueError):
                QwenProvider(client, ds)
            with pytest.raises(ValueError):
                DeepSeekProvider(client, qw)

    asyncio.run(run())


def test_same_prompt_and_gate_for_both_vendors_is_compatibility_not_quality(sample):
    async def run():
        task_id, requests, reports = uuid4(), [], []

        def handler(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json=response(sample))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            ds = ReviewerSettings(_env_file=None, enabled=True, api_key="deepseek-test-key")
            qw = settings()
            for adapter, config in [
                (DeepSeekProvider(client, ds), ds),
                (QwenProvider(client, qw), qw),
            ]:
                reports.append(await AIReviewer(adapter, config).review(task_id, *sample))
        assert requests[0]["messages"] == requests[1]["messages"]
        assert reports[0].model_dump(exclude={"generated_at"}) == reports[1].model_dump(
            exclude={"generated_at"}
        )
        assert reports[0].status == "completed" and reports[0].findings == sample[1].findings

    asyncio.run(run())
