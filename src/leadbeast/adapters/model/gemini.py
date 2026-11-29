"""Google Gemini ModelClient.

Uses the native generativelanguage.googleapis.com REST API (not OpenAI-
compatible). Set LB_MODEL_PROVIDER=gemini, GEMINI_API_KEY=..., and
optionally GEMINI_MODEL (default: gemini-2.0-flash). Free tier is 15
req/min on 2.0 Flash.
"""

from __future__ import annotations

import httpx

from leadbeast.adapters.protocols import HealthReport, ModelClient
from leadbeast.config import get_settings


class GeminiModel(ModelClient):
    key = "gemini"

    def __init__(self) -> None:
        s = get_settings()
        self._api_key = s.gemini_api_key
        self._model = s.gemini_model
        self._client = httpx.AsyncClient(
            base_url="https://generativelanguage.googleapis.com/v1beta",
            timeout=60.0,
            headers={"content-type": "application/json"},
        )

    async def generate(
        self, *, system: str, prompt: str, max_tokens: int = 1024
    ) -> str:
        if not self._api_key:
            raise RuntimeError("GEMINI_API_KEY not configured")
        # Gemini wants system instructions via `systemInstruction` and the
        # actual prompt as a `parts` content block.
        resp = await self._client.post(
            f"/models/{self._model}:generateContent",
            params={"key": self._api_key},
            json={
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"parts": [{"text": prompt}], "role": "user"}],
                "generationConfig": {"maxOutputTokens": max_tokens},
            },
        )
        resp.raise_for_status()
        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            return ""
        parts = candidates[0].get("content", {}).get("parts", [])
        if not parts:
            return ""
        return str(parts[0].get("text", "")).strip()

    async def health(self) -> HealthReport:
        if not self._api_key:
            return HealthReport(key=self.key, status="off", detail="GEMINI_API_KEY unset")
        return HealthReport(key=self.key, status="healthy", detail=self._model)
