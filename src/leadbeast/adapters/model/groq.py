"""Groq ModelClient — OpenAI-compatible, fastest free-tier inference.

Set LB_MODEL_PROVIDER=groq, GROQ_API_KEY=gsk-..., and optionally
GROQ_MODEL (default: llama-3.3-70b-versatile). Free tier allows ~30
req/min — enough for a solo operator's draft pipeline.
"""

from __future__ import annotations

from leadbeast.adapters.model.openai_compat import OpenAICompatModel
from leadbeast.config import get_settings


class GroqModel(OpenAICompatModel):
    def __init__(self) -> None:
        s = get_settings()
        super().__init__(
            base_url="https://api.groq.com/openai/v1",
            api_key=s.groq_api_key,
            model=s.groq_model,
            provider_key="groq",
        )
