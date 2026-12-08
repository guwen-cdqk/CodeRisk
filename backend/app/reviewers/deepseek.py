"""DeepSeek adapter; shared transport keeps vendor-independent guards identical."""

import httpx

from app.reviewers.chat_http import JSONChatProvider
from app.reviewers.provider import ModelInput, ReviewerSettings

ENDPOINT = "https://api.deepseek.com/chat/completions"


class DeepSeekProvider(JSONChatProvider):
    endpoint = ENDPOINT
    provider_name = "deepseek"

    def __init__(self, client: httpx.AsyncClient, settings: ReviewerSettings) -> None:
        if not isinstance(settings, ReviewerSettings):
            raise ValueError("DeepSeek requires its own provider configuration")
        super().__init__(client, settings)

    def _request_body(self, request: ModelInput) -> dict:
        return {**super()._request_body(request), "thinking": {"type": "disabled"}}
