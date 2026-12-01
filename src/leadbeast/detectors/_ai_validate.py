"""Shared AI-validator — reads from the per-business audit cache.

detect_stage now calls `audit_business()` once at the top (see
`_ai_audit.py`) and stashes the result on `business["_ai_audit"]`. Each
detector grabs its own slot via `ai_signal_from_audit()` — no extra LLM
call per detector.
"""

from __future__ import annotations

from typing import Any

from leadbeast.adapters.protocols import DetectorResult
from leadbeast.db.models import Confidence, EvidenceState


def ai_signal_from_audit(
    *,
    business: dict[str, Any],
    signal: str,
    audit_key: str,
    detector_version: str = "ai-0.2.0",
) -> DetectorResult:
    """Pull one signal's verdict from the shared `_ai_audit` cache.

    `signal`     — the evidence_event.signal name to write (DB-level).
    `audit_key`  — the key inside `_ai_audit` the LLM filled in.

    Returns a DetectorResult. State is OBSERVED_YES / OBSERVED_NO / UNKNOWN
    based on the YES/NO/UNKNOWN answer. The LLM's one-sentence rationale
    becomes `ai_span` so the DB check constraint stays satisfied.
    """
    audit = business.get("_ai_audit") or {}
    slot = audit.get(audit_key) if isinstance(audit, dict) else None
    if not slot or not isinstance(slot, dict):
        return _unknown(signal, "LLM audit not cached (model off / unparseable)", detector_version)

    answer = str(slot.get("answer", "UNKNOWN")).upper().strip()
    reason = str(slot.get("reason", "")).strip() or f"no rationale for {audit_key}"
    reason = reason[:280]

    if answer == "YES":
        state, conf = EvidenceState.OBSERVED_YES, Confidence.MEDIUM
    elif answer == "NO":
        state, conf = EvidenceState.OBSERVED_NO, Confidence.MEDIUM
    else:
        state, conf = EvidenceState.UNKNOWN, Confidence.LOW

    return DetectorResult(
        signal=signal,
        state=state,
        value={
            "answer": answer,
            "reason": reason,
            "source": "ai_audit",
            "audit_key": audit_key,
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
        value={"reason": reason, "source": "ai_audit_miss"},
        confidence=Confidence.LOW,
        detector_version=version,
        ai_extracted=False,
        ai_span=None,
    )
