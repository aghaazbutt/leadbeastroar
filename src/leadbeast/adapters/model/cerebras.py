"""Cerebras ModelClient — OpenAI-compatible, Llama inference on CS-3 hardware.

Set LB_MODEL_PROVIDER=cerebras, CEREBRAS_API_KEY=..., and optionally
CEREBRAS_MODEL (default: llama3.3-70b). Free tier with very fast inference.
"""

from __future__ import annotations

from leadbeast.adapters.model.openai_compat import OpenAICompatModel
from leadbeast.config import get_settings


class CerebrasModel(OpenAICompatModel):
    def __init__(self) -> None:
        s = get_settings()
        super().__init__(
            base_url="https://api.cerebras.ai/v1",
            api_key=s.cerebras_api_key,
            model=s.cerebras_model,
            provider_key="cerebras",
        )
