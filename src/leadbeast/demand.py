"""v3.7 §23 — Skill-based targeting / demand_signal.

The demand_signal pipeline:

    listing.text ──┬──► _is_explicit_request ──► kind = "asking"
                   │
                   └── keyword match ────────► kind = "gap_<keyword>"

    detect_demand_signals(business, profile, enabled_sources, now)
        → iterable[DemandSignal]

Each DemandSignal is folded into Facts (ResolvedState) by `apply_demand_signal`,
which is pure: it returns updated Facts and NEVER mutates ScoreState directly.
A subsequent score(facts, pack) call is what changes the total. This matches
the §23.6 acceptance test verbatim.

Sources can be gated on/off per profile. Signals may carry an `expires_at`;
expired signals are excluded by `apply_demand_signal` so re-scoring after
freshness lapses drops the contribution without needing DB changes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Iterable, Mapping

from leadbeast.db.models import Confidence, EvidenceState
from leadbeast.evidence.fold import ResolvedState, SignalState

# How long a fresh demand_signal remains in play before it's considered stale.
# A fresh detector pass will re-emit live signals; stale ones silently drop
# out of scoring. 30 days is the same window as the §18/Trigger-B registration.
DEFAULT_TTL_DAYS: int = 30

# Phrases that promote a demand_signal from "gap" to explicit "asking". Kept
# intentionally narrow — a weak match stays as a gap signal.
_EXPLICIT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(help|hiring|hire|wanted|need\w*|looking for)\b", re.I),
    re.compile(r"\b(seeking|urgent(?:ly)?|immediate(?:ly)?)\b", re.I),
    re.compile(r"\?[\s!]*$"),  # ends in a question mark
)


@dataclass(frozen=True)
class DemandSignal:
    """One demand_signal, as produced by a demand-source detector.

    Fields map 1:1 to the §23 spec:
      kind: "asking" (explicit request) or a gap-signal subtype, e.g.
            "visibility" / "hiring" / "demand". Anything other than "asking"
            is folded into Facts as `gap_signal_<kind>`.
      source: the enabled source that produced the signal (e.g. "job_board",
              "permit", "program_list"). Rejected if the source is disabled.
      evidence_text: the raw listing text that matched. Stored verbatim —
              never edited — per the §23.6 acceptance test.
      observed_at: when the detector saw this (used for TTL math).
      expires_at: optional; when None, DEFAULT_TTL_DAYS from observed_at.
    """

    kind: str
    source: str
    evidence_text: str
    observed_at: datetime
    expires_at: datetime | None = None

    @property
    def effective_expiry(self) -> datetime:
        if self.expires_at is not None:
            return self.expires_at
        return self.observed_at + timedelta(days=DEFAULT_TTL_DAYS)

    def is_fresh(self, now: datetime | None = None) -> bool:
        now = now or datetime.now(UTC)
        return now < self.effective_expiry


def _is_explicit_request(text: str) -> bool:
    """§23 heuristic: does the listing text explicitly ask for help?

    Narrow by design — a weak match stays as a gap signal rather than being
    promoted to "asking". Callers should pass the listing title+body, not
    cleaned-up or paraphrased text.
    """
    if not text:
        return False
    return any(p.search(text) for p in _EXPLICIT_PATTERNS)


def _signal_name_for(signal: DemandSignal) -> str:
    """The Facts key this signal lands under.

    Per spec §23:
      "asking"    → "asking_for_help"
      other kinds → "gap_signal_<kind>"
    """
    if signal.kind == "asking":
        return "asking_for_help"
    return f"gap_signal_{signal.kind}"


def apply_demand_signal(
    facts: ResolvedState,
    signal: DemandSignal,
    *,
    now: datetime | None = None,
) -> ResolvedState:
    """Fold a DemandSignal into Facts. Pure: returns a new ResolvedState.

    Never mutates the input. Expired signals are dropped (identity). If a
    signal of the same name is already present, the fresher one wins
    (tie-broken by observed_at); same semantics as the rest of fold().

    This matches §23.6 verbatim:
      "apply_demand_signal() never mutates ScoreState directly — it returns
       updated Facts, and a subsequent score(facts, pack) call is what
       changes the total."
    """
    if not signal.is_fresh(now):
        return facts

    name = _signal_name_for(signal)
    new_state = SignalState(
        signal=name,
        state=EvidenceState.OBSERVED_YES,
        value={"evidence_text": signal.evidence_text, "source": signal.source},
        confidence=Confidence.MEDIUM,
        source_key=signal.source,
        detector_version="demand/0.1.0",
        observed_at=signal.observed_at,
    )

    merged: dict[str, SignalState] = dict(facts.signals)
    existing = merged.get(name)
    if existing is None or existing.observed_at <= signal.observed_at:
        merged[name] = new_state

    return ResolvedState(signals=merged)


def detect_demand_signals(
    *,
    listing_text: str,
    source: str,
    profile: Mapping[str, object],
    do_not_contact: bool = False,
    now: datetime | None = None,
) -> list[DemandSignal]:
    """§23 M4 detector: match a listing against a profile's keywords.

    Spec contract (§23.6 acceptance test):
      - A listing matching a profile's keywords + an enabled source produces
        exactly one demand_signal.
      - A listing for a do-not-contact business produces no demand_signal.
      - kind="asking" only set when _is_explicit_request returns true.
      - Disabling a source stops new signals from it without touching
        existing rows.
      - evidence_text is unedited.

    profile shape:
        {
          "keywords": [...],             # case-insensitive match
          "enabled_sources": [...],      # a source must be listed to emit
        }
    """
    if do_not_contact:
        return []

    enabled = {s for s in profile.get("enabled_sources", []) or []}
    if source not in enabled:
        return []

    keywords = [str(k) for k in (profile.get("keywords") or []) if k]
    if not keywords:
        return []

    text = listing_text or ""
    matched = _first_keyword_match(text, keywords)
    if matched is None:
        return []

    kind = "asking" if _is_explicit_request(text) else "demand"
    observed = now or datetime.now(UTC)
    return [
        DemandSignal(
            kind=kind,
            source=source,
            evidence_text=text,  # verbatim — spec requires this
            observed_at=observed,
        )
    ]


def _first_keyword_match(text: str, keywords: Iterable[str]) -> str | None:
    lowered = text.lower()
    for kw in keywords:
        kw_s = kw.strip().lower()
        if not kw_s:
            continue
        if kw_s in lowered:
            return kw
    return None
