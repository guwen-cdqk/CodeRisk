"""Explicit B/C application composition; credentials stay on the server."""

from typing import Literal

from fastapi import FastAPI
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.analyzers.analyzer import PythonCodeAnalyzer
from app.core.config import ROOT, Settings
from app.core.errors import ModuleError
from app.main import create_app
from app.reviewers.ai_reviewer import AIReviewer
from app.reviewers.deepseek import DeepSeekProvider
from app.reviewers.provider import QwenSettings, ReviewerSettings
from app.reviewers.qwen import QwenProvider
from app.services.contracts import PullRequestSource


class RuntimeSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CODERISK_AI_", env_file=ROOT / ".env", extra="ignore"
    )
    provider: Literal["fake", "deepseek", "qwen"] = "fake"


def create_runtime_app(
    settings: Settings | None = None,
    runtime: RuntimeSettings | None = None,
    *,
    gateway: PullRequestSource | None = None,
) -> FastAPI:
    settings = settings or Settings()
    runtime = runtime or RuntimeSettings()
    factory = None
    if runtime.provider != "fake":
        if settings.mock_enabled:
            raise ModuleError("LLM_INVALID_INPUT", "Disable mock mode to select a model provider")
        model = ReviewerSettings() if runtime.provider == "deepseek" else QwenSettings()
        if not model.enabled:
            raise ModuleError(
                "LLM_DISABLED", "Selected model provider is disabled", status_code=503
            )
        if not model.api_key or not model.api_key.get_secret_value().strip():
            raise ModuleError(
                "LLM_NOT_CONFIGURED", "Model credentials are missing", status_code=503
            )
        provider = DeepSeekProvider if runtime.provider == "deepseek" else QwenProvider

        def factory(client):
            return AIReviewer(provider(client, model), model)

    return create_app(
        settings,
        gateway=gateway,
        analyzer=PythonCodeAnalyzer(),
        reviewer_factory=factory,
    )
