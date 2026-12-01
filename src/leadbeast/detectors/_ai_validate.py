"""Shared AI-validator for detectors that can't check deterministically.

Several signals (branding consistency, AI-chat naming, AI Overview
naming, backlink strength) would normally need a paid API (Ahrefs,
AI-chat probe, etc.). Instead of returning a blank UNKNOWN, we ask
the already-configured LLM (Groq by default) a short, focused
question about the business and treat its answer as inference-grade
evidence.

The prompts are intentionally tight:
  - one signal per call
  - answer must be YES / NO / UNKNOWN + a one-sentence rationale
  - the rationale becomes `ai_span` so the DB constraint
    `ck_ai_extracted_requires_span` stays satisfied.
"""

from __future__ import annotations

import json
import re
from typing import Any

from leadbeast.adapters import ModelClient
from leadbeast.adapters.protocols import DetectorResult
from leadbeast.adapters.registry import registry
from leadbeast.db.models import Confidence, EvidenceState


async def ai_validate_signal(
    *,
    business: dict[str, Any],
    signal: str,
    question: str,
    detector_version: str = "ai-0.1.0",
) -> DetectorResult:
    """Ask the configured LLM a short YES/NO question about a business
    and wrap the response as a DetectorResult.

    If the LLM isn't reachable (missing key, rate-limited, bad JSON),
    we fall back to an UNKNOWN row so the detector still records
    SOMETHING instead of silently empty. The score engine treats
    UNKNOWN as "no evidence for this axis" — never as a penalty.
    """
    name = str(business.get("name") or "").strip()
    website = str(business.get("website") or "").strip()
    city = str(business.get("city") or "").strip()
    category = str(business.get("category") or "").strip()

    # Anything we can't even describe → no point calling the LLM.
    if not name:
        return _unknown(signal, "no business name to reason over", detector_version)

    try:
        client = registry.resolve(ModelClient)
    except LookupError:
        return _unknown(signal, "LLM not configured", detector_version)

    user_prompt = (
        f'Business: "{name}"'
        + (f" — category: {category}" if category else "")
        + (f" — city: {city}" if city else "")
        + (f" — website: {website}" if website else " — no website")
        + "\n\n"
        + question
        + "\n\nRespond with JSON only, exactly this shape:\n"
        '{"answer": "YES"|"NO"|"UNKNOWN", "reason": "<one short sentence>"}'
    )
    system_prompt = (
        "You validate small-business visibility signals. "
        "Be conservative — prefer UNKNOWN over guessing. "
        "Reason only from the business name, category, city and website — "
        "do not invent facts."
    )

    try:
        raw = await client.generate(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=120,
        )
    except Exception as exc:  # noqa: BLE001
        return _unknown(signal, f"LLM error: {type(exc).__name__}", detector_version)

    parsed = _extract_json(raw)
    if parsed is None:
        return _unknown(signal, "LLM returned non-JSON", detector_version)

    answer = str(parsed.get("answer", "")).upper().strip()
    reason = str(parsed.get("reason", "")).strip() or "no rationale given"
    reason = reason[:280]  # DB ai_span is TEXT but keep it short

    if answer == "YES":
        state = EvidenceState.OBSERVED_YES
        conf = Confidence.MEDIUM
    elif answer == "NO":
        state = EvidenceState.OBSERVED_NO
        conf = Confidence.MEDIUM
    else:
        state = EvidenceState.UNKNOWN
        conf = Confidence.LOW

    return DetectorResult(
        signal=signal,
        state=state,
        value={
            "answer": answer or "UNKNOWN",
            "reason": reason,
            "source": "ai_validator",
            "model_hint": "groq",
        },
        confidence=conf,
        detector_version=detector_version,
        ai_extracted=True,
        ai_span=reason,
    )


def _unknown(signal: str, reason: str, version: str) -> DetectorResult:
    return DetectorResult(
        signal=signal,
        state=EvidenceState.UNKNOWN,
        value={"reason": reason, "source": "ai_validator_fallback"},
        confidence=Confidence.LOW,
        detector_version=version,
        ai_extracted=False,
        ai_span=None,
    )


_JSON_RX = re.compile(r"\{.*?\}", re.DOTALL)


def _extract_json(text: str) -> dict[str, Any] | None:
    """Tolerant JSON extract — LLMs sometimes wrap in markdown or add prose."""
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass
    m = _JSON_RX.search(text)
    if m is None:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None
