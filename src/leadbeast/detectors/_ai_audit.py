"""One standard prompt → all AI-backed signals at once.

Previously each AI-backed detector made its own LLM call (backlinks,
branding, AEO, GEO, social FB, social IG = 6 calls per business). That
cost 6× tokens and hit Groq rate limits.

Now `audit_business()` fires ONE short structured prompt that asks the
model to return every AI-assessable signal at once, as JSON. The result
is cached onto `business["_ai_audit"]` so each detector just reads its
own slot instead of re-calling.

Prompt shape is deliberately small (~200 tokens in, ~200 out). The
model only reasons from name + category + city + website — not from
real data it can't see — and must answer YES/NO/UNKNOWN per signal
with a one-sentence rationale.
"""

from __future__ import annotations

import json
import re
from typing import Any

from leadbeast.adapters import ModelClient
from leadbeast.adapters.registry import registry
from leadbeast.logging import get_logger

log = get_logger("ai_audit")

# Round-robin cursor across providers so audit load is shared.
# Call 0 → provider A primary, Call 1 → provider B primary, …
# Each call still falls through to the other if its primary errors.
_rr_cursor = 0

_SIGNALS = [
    # (key,                   question for the LLM)
    ("backlinks_ok",          "would this biz have 10+ independent inbound links (directories, press, reviews)"),
    ("branding_consistent",   "does the brand feel clearly positioned (named, niche-clear, memorable)"),
    ("named_by_ai_chat",      "would a general-purpose AI assistant name this biz in a 'best X in CITY' answer"),
    ("named_in_ai_overview",  "would Google's AI Overview name this biz for its category + city query"),
    ("facebook_active",       "does this biz plausibly maintain a Facebook page with a post at least monthly"),
    ("instagram_active",      "does this biz plausibly maintain Instagram with a post at least weekly"),
]


async def audit_business(business: dict[str, Any]) -> dict[str, Any]:
    """Run one short prompt that returns every AI-inferable signal.

    Returns `{signal: {answer: YES|NO|UNKNOWN, reason: str}}`.
    On any failure returns `{}` — callers degrade to UNKNOWN cleanly.
    """
    name = str(business.get("name") or "").strip()
    if not name:
        return {}

    # Round-robin across available providers so neither Groq nor Gemini
    # gets stressed. Each call picks a different primary; if that one
    # errors (429, timeout, bad JSON) we fall through to the other.
    # Drafts stay on Groq (registry.get) because they need the speed —
    # audit is where the load-balance matters.
    from leadbeast.adapters.model.gemini import GeminiModel
    from leadbeast.config import get_settings

    global _rr_cursor
    settings = get_settings()
    chain: list[ModelClient] = []
    try:
        chain.append(registry.get(ModelClient))  # Groq per LB_MODEL_PROVIDER
    except LookupError:
        pass
    if settings.gemini_api_key:
        chain.append(GeminiModel())
    if not chain:
        return {}
    # Rotate: even calls try Groq first, odd calls try Gemini first.
    start = _rr_cursor % len(chain)
    _rr_cursor += 1
    providers = chain[start:] + chain[:start]
    client = providers[0]  # for the prompt-build block below

    category = str(business.get("category") or "").strip() or "unknown category"
    city = str(business.get("city") or "").strip() or "unknown city"
    website = str(business.get("website") or "").strip() or "no website"

    # Build the signal rubric compactly.
    rubric = "\n".join(f'  "{k}": "{q}"' for k, q in _SIGNALS)
    system_prompt = (
        "You rate small-business visibility signals from bare facts. "
        "Be conservative — prefer UNKNOWN to guessing. Reason only from "
        "name, category, city and website presence. Do NOT invent facts."
    )
    user_prompt = (
        f"BUSINESS\n"
        f"  name: {name}\n"
        f"  category: {category}\n"
        f"  city: {city}\n"
        f"  website: {website}\n\n"
        f"SIGNALS (answer YES / NO / UNKNOWN with one short reason each):\n"
        f"{{\n{rubric}\n}}\n\n"
        "Return JSON only, this shape exactly:\n"
        '{"signals": {\n'
        '  "backlinks_ok":          {"answer": "...", "reason": "..."},\n'
        '  "branding_consistent":   {"answer": "...", "reason": "..."},\n'
        '  "named_by_ai_chat":      {"answer": "...", "reason": "..."},\n'
        '  "named_in_ai_overview":  {"answer": "...", "reason": "..."},\n'
        '  "facebook_active":       {"answer": "...", "reason": "..."},\n'
        '  "instagram_active":      {"answer": "...", "reason": "..."}\n'
        '}}'
    )

    raw: str = ""
    last_err: str | None = None
    for provider in providers:
        try:
            raw = await provider.generate(
                system=system_prompt,
                prompt=user_prompt,
                max_tokens=500,
            )
            if raw:
                if provider is not providers[0]:
                    log.info("ai_audit.fallback_hit", business=name,
                             provider=getattr(provider, "key", type(provider).__name__))
                break
        except Exception as exc:  # noqa: BLE001
            last_err = f"{type(exc).__name__}: {exc}"
            # Keep trying the next provider in the chain.
            continue
    if not raw:
        log.warning("ai_audit.all_providers_failed", business=name, error=last_err or "no response")
        return {}

    parsed = _extract_json(raw)
    if not parsed or not isinstance(parsed.get("signals"), dict):
        log.info("ai_audit.unparseable", business=name)
        return {}

    cleaned: dict[str, dict[str, str]] = {}
    for key, _ in _SIGNALS:
        slot = parsed["signals"].get(key, {}) or {}
        answer = str(slot.get("answer", "UNKNOWN")).upper().strip()
        if answer not in ("YES", "NO", "UNKNOWN"):
            answer = "UNKNOWN"
        reason = str(slot.get("reason", "")).strip()[:280] or f"no rationale for {key}"
        cleaned[key] = {"answer": answer, "reason": reason}
    return cleaned


_JSON_RX = re.compile(r"\{.*\}", re.DOTALL)


def _extract_json(text: str) -> dict[str, Any] | None:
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
