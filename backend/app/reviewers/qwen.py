"""Qwen Flash, Beijing region. Credentials and optional workspace are server configuration."""

import httpx

from app.reviewers.chat_http import JSONChatProvider
from app.reviewers.provider import ModelInput, QwenSettings

ENDPOINT = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"


class QwenProvider(JSONChatProvider):
    provider_name = "qwen"

    def __init__(self, client: httpx.AsyncClient, settings: QwenSettings) -> None:
        if not isinstance(settings, QwenSettings):
            raise ValueError("Qwen requires its own provider configuration")
        super().__init__(client, settings)
        workspace = self._settings.workspace_id
        self.endpoint = (
            f"https://{workspace}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions"
            if workspace
            else ENDPOINT
        )

    def _request_body(self, request: ModelInput) -> dict:
        return {**super()._request_body(request), "enable_thinking": False}
