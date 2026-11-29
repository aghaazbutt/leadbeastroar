"""OpenAI-compatible ModelClient base.

Many providers (Groq, Cerebras, OpenAI itself, OpenRouter, Together, etc.)
expose a `/v1/chat/completions` endpoint shaped identically to OpenAI's.
This class is the generic client — subclass or instantiate with the right
base_url + api_key + model.
"""

from __future__ import annotations

import httpx

from leadbeast.adapters.protocols import HealthReport, ModelClient


class OpenAICompatModel(ModelClient):
    """Generic chat-completions client. Subclasses set `key`, defaults."""

    key = "openai-compat"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        provider_key: str | None = None,
    ) -> None:
        if provider_key:
            self.key = provider_key
        self._api_key = api_key
        self._model = model
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=60.0,
            headers={
                "Authorization": f"Bearer {api_key}",
                "content-type": "application/json",
            },
        )

    async def generate(
        self, *, system: str, prompt: str, max_tokens: int = 1024
    ) -> str:
        if not self._api_key:
            raise RuntimeError(f"{self.key} API key not configured")
        resp = await self._client.post(
            "/chat/completions",
            json={
                "model": self._model,
                "max_tokens": max_tokens,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
            },
        )
        resp.raise_for_status()
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            return ""
        return str(choices[0].get("message", {}).get("content", "")).strip()

    async def health(self) -> HealthReport:
        if not self._api_key:
            return HealthReport(key=self.key, status="off", detail="API key unset")
        return HealthReport(key=self.key, status="healthy", detail=self._model)
