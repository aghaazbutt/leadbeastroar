"""Pure scoring engine.

Takes a ResolvedState (signal → state) + pack weights → ScoreResult.
Deterministic. No I/O. Reruns are cheap by design.

Sub-scores are the four quadrants from the UI dossier:
    need            — gap evidence (low visibility, outdated site, no reviews)
    ability_to_pay  — operating indicators (website presence, employees, ad spend)
    timing          — recency signals (hiring, moved, new owner)
    reachability    — contact completeness

v3.7 §26.6 "basic qualification gate" — four optional pre-score gates that
exclude (demote to Class D) when ON and the business explicitly fails them:
    franchise    — pack.gate_franchise   (ON/OFF, default OFF)
    license      — pack.gate_license     (ON/OFF, default OFF)
    review_count — pack.gate_review_count (ON/OFF) + pack.min_review_count
    rating       — pack.gate_rating      (ON/OFF) + pack.min_rating

The "unknown never fails" rule (v3.7 Class-A gate list, bullet 8) lives in
_check_optional_gates — an UNKNOWN signal state never trips a gate, only an
explicit observed_no does.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from leadbeast.db.models import Confidence, EvidenceState, LeadClass
from leadbeast.evidence import ResolvedState


@dataclass(frozen=True)
class ScoreResult:
    score: int
    lead_class: LeadClass
    confidence: Confidence
    sub_scores: dict[str, int]
    reasons: list[dict[str, object]] = field(default_factory=list)
    evidence_hash: str = ""


# Default sub-score composition weights (sum = 1.0). Packs can override.
DEFAULT_SUB_WEIGHTS: dict[str, float] = {
    "need": 0.45,
    "ability_to_pay": 0.20,
    "timing": 0.15,
    "reachability": 0.20,
}

# Signal → (sub_score, contribution when OBSERVED_YES vs OBSERVED_NO).
# OBSERVED_YES contributes toward the GAP being present (bad for the business,
# good for the pitch). OBSERVED_NO contributes negatively (the gap isn't there).
DEFAULT_SIGNAL_MAP: dict[str, tuple[str, int, int]] = {
    "website_reachable":    ("ability_to_pay", -40, +30),
    "https_present":        ("ability_to_pay",  +0, +25),
    "business_hours_on_site": ("reachability", -15, +10),
    "has_phone":            ("reachability", -20, +20),
    "has_email":            ("reachability", -15, +15),
    "visibility_gap":       ("need",         +40, -10),
    "outdated_site":        ("need",         +30, -10),
    "no_recent_reviews":    ("need",         +20, -10),
    "recent_hiring":        ("timing",       +25,  +0),
    "recent_move":          ("timing",       +20,  +0),
    "ad_spend_detected":    ("ability_to_pay", +15, -10),
    # v3.7 §23 — skill-based targeting / demand_signal. Default weight for
    # the explicit "asking" signal; packs override via
    # pack.weights.timing.asking_for_help. Non-asking gap signals land under
    # keys like `gap_signal_demand` and inherit the same default unless the
    # pack overrides a specific one in pack.weights.signals.
    "asking_for_help":      ("timing",       +25,  +0),
}

# §23 — the default "gap_signal_*" entry, consulted when a demand signal
# comes in with a kind other than "asking" and no explicit pack override.
DEFAULT_GAP_SIGNAL: tuple[str, int, int] = ("timing", +15, +0)


def score(
    resolved: ResolvedState,
    *,
    pack_version: str,
    pack_weights: dict[str, object] | None = None,
) -> ScoreResult:
    weights: dict[str, float] = dict(DEFAULT_SUB_WEIGHTS)
    signal_map: dict[str, tuple[str, int, int]] = dict(DEFAULT_SIGNAL_MAP)

    if pack_weights:
        if "sub_weights" in pack_weights and isinstance(pack_weights["sub_weights"], dict):
            for k, v in pack_weights["sub_weights"].items():  # type: ignore[union-attr]
                if isinstance(v, (int, float)):
                    weights[k] = float(v)
        if "signals" in pack_weights and isinstance(pack_weights["signals"], dict):
            for signal_name, override in pack_weights["signals"].items():  # type: ignore[union-attr]
                if (
                    isinstance(override, dict)
                    and "sub" in override
                    and "yes" in override
                    and "no" in override
                ):
                    signal_map[signal_name] = (
                        str(override["sub"]),
                        int(override["yes"]),
                        int(override["no"]),
                    )
        # §23 — pack.weights.timing.asking_for_help short form (spec page 10).
        timing_conf = pack_weights.get("timing")
        if isinstance(timing_conf, dict):
            afh = timing_conf.get("asking_for_help")
            if isinstance(afh, (int, float)):
                prev = signal_map.get("asking_for_help", ("timing", +25, 0))
                signal_map["asking_for_help"] = (prev[0], int(afh), prev[2])

    # §23 — inject a default entry for any gap_signal_* keys present in the
    # resolved state, so ad-hoc kinds from new demand sources score without
    # needing per-signal pack overrides.
    for signal_name in resolved.signals:
        if signal_name.startswith("gap_signal_") and signal_name not in signal_map:
            signal_map[signal_name] = DEFAULT_GAP_SIGNAL

    sub_raw: dict[str, int] = {k: 0 for k in weights}
    reasons: list[dict[str, object]] = []
    hard_signals = 0
    ai_signals = 0
    unknown_signals = 0

    for signal_name, (sub, yes_delta, no_delta) in signal_map.items():
        sig = resolved.get(signal_name)
        if sig is None or sig.state is EvidenceState.UNKNOWN:
            unknown_signals += 1
            continue
        if sig.state is EvidenceState.OBSERVED_YES or sig.state is EvidenceState.MANUALLY_VERIFIED:
            delta = yes_delta
            hard_signals += 1
        elif sig.state is EvidenceState.OBSERVED_NO:
            delta = no_delta
            hard_signals += 1
        elif sig.state is EvidenceState.INFERRED:
            delta = yes_delta // 2
            ai_signals += 1
        elif sig.state is EvidenceState.CONFLICTING:
            continue
        else:  # NOT_DETECTED
            delta = no_delta // 2

        sub_raw[sub] = max(-100, min(100, sub_raw[sub] + delta))
        reasons.append(
            {
                "signal": signal_name,
                "state": sig.state.value,
                "delta": delta,
                "source": sig.source_key,
                "detector_version": sig.detector_version,
            }
        )

    composed = 0.0
    for sub, w in weights.items():
        normalized = (sub_raw.get(sub, 0) + 100) / 2  # map [-100, 100] → [0, 100]
        composed += w * normalized
    final = max(0, min(100, round(composed)))

    # v3.7 §26.6 — optional qualification gates. When ON and explicitly failed,
    # force the business to Class D with a gate-specific reason code before
    # normal thresholds apply.
    gate_failures = _check_optional_gates(resolved, pack_weights or {})
    for gf in gate_failures:
        reasons.append({"signal": gf["signal"], "state": "gate_failed",
                        "gate": gf["gate"], "delta": 0, "source": "pack_gate"})

    if gate_failures:
        lead_class = LeadClass.D
    else:
        lead_class = _classify(final, hard_signals, unknown_signals)
    confidence = _confidence(hard_signals, ai_signals, unknown_signals, len(signal_map))

    evidence_hash = _hash(resolved)

    return ScoreResult(
        score=final,
        lead_class=lead_class,
        confidence=confidence,
        sub_scores={k: (v + 100) // 2 for k, v in sub_raw.items()},
        reasons=reasons,
        evidence_hash=evidence_hash,
    )


def _check_optional_gates(
    resolved: ResolvedState, pack_weights: dict[str, object]
) -> list[dict[str, object]]:
    """v3.7 §26.6 — check the four optional gates. Return list of failed ones.

    Each gate:
      - OFF by default; the pack turns it ON
      - An UNKNOWN or missing signal state never fails the gate
      - Only an explicit observed_no / value below threshold fails it
    """
    failures: list[dict[str, object]] = []

    if _gate_on(pack_weights, "gate_franchise"):
        fr = resolved.get("is_franchise")
        if fr is not None and fr.state is EvidenceState.OBSERVED_YES:
            failures.append({"gate": "franchise", "signal": "is_franchise"})

    if _gate_on(pack_weights, "gate_license"):
        lic = resolved.get("licence_active")
        if lic is not None and lic.state is EvidenceState.OBSERVED_NO:
            failures.append({"gate": "license", "signal": "licence_active"})

    if _gate_on(pack_weights, "gate_review_count"):
        rev = resolved.get("review_count")
        min_count = _pack_int(pack_weights, "min_review_count", 20)
        if rev is not None and rev.state is EvidenceState.OBSERVED_YES:
            value = (rev.value or {}).get("count") if isinstance(rev.value, dict) else None
            if isinstance(value, int) and value < min_count:
                failures.append({"gate": "review_count", "signal": "review_count"})

    if _gate_on(pack_weights, "gate_rating"):
        rt = resolved.get("google_rating")
        min_rating = _pack_float(pack_weights, "min_rating", 3.5)
        if rt is not None and rt.state is EvidenceState.OBSERVED_YES:
            value = (rt.value or {}).get("value") if isinstance(rt.value, dict) else None
            if isinstance(value, (int, float)) and value < min_rating:
                failures.append({"gate": "rating", "signal": "google_rating"})

    return failures


def _gate_on(pack_weights: dict[str, object], key: str) -> bool:
    v = pack_weights.get(key)
    return isinstance(v, bool) and v


def _pack_int(pack_weights: dict[str, object], key: str, default: int) -> int:
    v = pack_weights.get(key)
    return int(v) if isinstance(v, (int, float)) else default


def _pack_float(pack_weights: dict[str, object], key: str, default: float) -> float:
    v = pack_weights.get(key)
    return float(v) if isinstance(v, (int, float)) else default


def _classify(final: int, hard: int, unknown: int) -> LeadClass:
    """v3.7 class thresholds (closes audit finding #1, §9 / §15.6):
        A — Priority : score ≥ 70, all gates passed, coverage adequate (hard ≥ 3)
        B — Develop  : score 55-69
        C — Monitor  : score 40-54
        D — Suppress : score < 40 or failed gate / excessive unknowns
    Review (returned by caller when identity conflicts or very low coverage;
    not a class here but the policy layer substitutes it before display).
    """
    if unknown > 7:
        return LeadClass.D
    if final >= 70 and hard >= 3:
        return LeadClass.A
    if final >= 55:
        return LeadClass.B
    if final >= 40:
        return LeadClass.C
    return LeadClass.D


def _confidence(hard: int, ai: int, unknown: int, total: int) -> Confidence:
    if total == 0:
        return Confidence.LOW
    coverage = (hard + ai) / total
    if coverage >= 0.7 and hard >= 3:
        return Confidence.HIGH
    if coverage >= 0.4:
        return Confidence.MEDIUM
    return Confidence.LOW


def _hash(resolved: ResolvedState) -> str:
    payload = json.dumps(
        {
            s: {
                "state": st.state.value,
                "source": st.source_key,
                "version": st.detector_version or "",
                "observed_at": st.observed_at.isoformat(),
            }
            for s, st in sorted(resolved.signals.items())
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
