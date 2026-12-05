"""Bounded JSON chat transport shared by the two explicit vendor adapters."""

import asyncio
import json
import logging

import httpx

from app.core.errors import ModuleError
from app.reviewers.provider import ModelInput, ModelReply, ModelSettings, ReviewDraft, TokenUsage

logger = logging.getLogger(__name__)


def _invalid_response() -> ModuleError:
    return ModuleError("LLM_INVALID_RESPONSE", "Model response is invalid or incomplete")


class JSONChatProvider:
    """Caller owns the AsyncClient; use a client without automatic transport retries."""

    endpoint: str
    provider_name: str

    def __init__(self, client: httpx.AsyncClient, settings: ModelSettings) -> None:
        self._client = client
        self._settings = settings.model_copy(deep=True)

    async def generate(self, request: ModelInput) -> ModelReply:
        settings = self._settings
        if not settings.enabled:
            raise ModuleError("LLM_DISABLED", "External model calls are disabled", status_code=503)
        key = settings.api_key.get_secret_value() if settings.api_key else ""
        if not key.strip():
            raise ModuleError(
                "LLM_NOT_CONFIGURED", "Model credentials are missing", status_code=503
            )
        if not key.isascii() or any(ord(char) < 33 or ord(char) > 126 for char in key):
            raise ModuleError(
                "LLM_NOT_CONFIGURED", "Model credentials are invalid", status_code=503
            )
        if [message.role for message in request.messages] != ["system", "user"] or sum(
            len(message.content) for message in request.messages
        ) > settings.max_input_chars:
            raise ModuleError(
                "LLM_INVALID_INPUT", "Model input is invalid or too large", status_code=422
            )
        body = self._request_body(request)

        try:
            # Outer deadline bounds total wall time as well as the per-operation HTTP timeout.
            async with asyncio.timeout(settings.timeout_seconds):
                async with self._client.stream(
                    "POST",
                    self.endpoint,
                    headers={"Authorization": f"Bearer {key}"},
                    json=body,
                    timeout=settings.timeout_seconds,
                    follow_redirects=False,
                ) as response:
                    self._check_status(response.status_code)
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(data) + len(chunk) > settings.max_response_bytes:
                            raise ModuleError(
                                "LLM_RESPONSE_TOO_LARGE",
                                "Model response exceeds the configured limit",
                            )
                        data.extend(chunk)
                result = self._decode(bytes(data), request.prompt_version)
        except (TimeoutError, httpx.TimeoutException):
            raise ModuleError("LLM_TIMEOUT", "Model request timed out", retryable=True) from None
        except httpx.TransportError:
            raise ModuleError(
                "LLM_UNAVAILABLE", "Model service is unavailable", retryable=True
            ) from None
        logger.info(
            "model_draft_received provider=%s model=%s prompt_version=%s",
            self.provider_name,
            settings.model,
            request.prompt_version,
        )
        return result

    def _request_body(self, request: ModelInput) -> dict:
        return {
            "model": self._settings.model,
            "messages": [message.model_dump() for message in request.messages],
            "response_format": {"type": "json_object"},
            "max_tokens": self._settings.max_output_tokens,
            "temperature": 0,
            "stream": False,
        }

    @staticmethod
    def _check_status(status: int) -> None:
        # Never surface the remote error body, which may echo credentials or private source.
        if status == 200:
            return
        if status in (401, 403):
            raise ModuleError("LLM_AUTH_FAILED", "Model credentials were rejected")
        if status == 402:
            raise ModuleError("LLM_BALANCE_EXHAUSTED", "Model account has insufficient balance")
        if status == 429:
            raise ModuleError(
                "LLM_RATE_LIMITED", "Model service rate limit reached", retryable=True
            )
        if status in (408, 500, 502, 503, 504):
            raise ModuleError("LLM_UNAVAILABLE", "Model service is unavailable", retryable=True)
        raise ModuleError("LLM_REQUEST_REJECTED", "Model service rejected the request")

    @staticmethod
    def _decode(data: bytes, prompt_version: str) -> ModelReply:
        try:
            envelope = json.loads(data)
            choices = envelope["choices"]
            if not isinstance(choices, list) or len(choices) != 1:
                raise _invalid_response()
            choice = choices[0]
            if choice["finish_reason"] == "length":
                raise ModuleError("LLM_OUTPUT_TRUNCATED", "Model output reached its token limit")
            message = choice["message"]
            if (
                choice["finish_reason"] != "stop"
                or message.get("role") != "assistant"
                or message.get("tool_calls")
                or not isinstance(message.get("content"), str)
                or not message["content"].strip()
            ):
                raise _invalid_response()
            model = envelope["model"]
            if not isinstance(model, str) or not model.strip() or len(model) > 128:
                raise _invalid_response()
            draft = ReviewDraft.model_validate_json(message["content"], strict=True)
            usage = envelope.get("usage")
            return ModelReply(
                draft=draft,
                model=model,
                prompt_version=prompt_version,
                usage=TokenUsage.model_validate(usage) if usage is not None else None,
            )
        except (KeyError, IndexError, TypeError, ValueError, AttributeError, RecursionError):
            raise _invalid_response() from None
