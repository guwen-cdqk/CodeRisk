"""C-owned model boundary. Drafts are unverified and must never be published directly."""

from dataclasses import dataclass
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.config import ROOT
from app.schemas.models import Schema, Severity, SourceLocation


class ReviewerSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CODERISK_LLM_", env_file=ROOT / ".env", extra="ignore"
    )
    enabled: bool = False
    api_key: SecretStr | None = None
    model: Literal["deepseek-flash", "deepseek-v4-pro"] = "deepseek-flash"
    timeout_seconds: float = Field(default=30, gt=0, le=120)
    max_input_chars: int = Field(default=50_000, ge=1000, le=200_000)
    max_output_tokens: int = Field(default=4096, ge=128, le=8192)
    max_response_bytes: int = Field(default=262_144, ge=1024, le=1_048_576)


class ChatMessage(Schema):
    model_config = ConfigDict(extra="forbid", frozen=True)
    role: Literal["system", "user"]
    content: str


class ModelInput(Schema):
    model_config = ConfigDict(extra="forbid", frozen=True)
    prompt_version: Literal["review-v1"] = "review-v1"
    messages: tuple[ChatMessage, ChatMessage]


class DraftFinding(Schema):
    """Only structure is checked here; location and evidence are not trusted yet."""

    category: str = Field(min_length=1, max_length=128)
    severity: Severity
    location: SourceLocation
    reason: str = Field(min_length=1, max_length=2000)
    evidence: str = Field(min_length=1, max_length=4000)
    suggestion: str = Field(min_length=1, max_length=2000)


class ReviewDraft(Schema):
    summary: str = Field(min_length=1, max_length=2000)
    findings: list[DraftFinding] = Field(max_length=20)


class TokenUsage(BaseModel):
    # Providers may add cached-token breakdowns; preserve only the common counters.
    model_config = ConfigDict(extra="ignore", strict=True)
    prompt_tokens: Annotated[int, Field(ge=0)]
    completion_tokens: Annotated[int, Field(ge=0)]
    total_tokens: Annotated[int, Field(ge=0)]


@dataclass(frozen=True)
class ModelReply:
    draft: ReviewDraft
    model: str
    prompt_version: str
    usage: TokenUsage | None


class ModelProvider(Protocol):
    async def generate(self, request: ModelInput) -> ModelReply:
        """Return an unverified draft or a safe ModuleError; caller owns report assembly."""
        ...
