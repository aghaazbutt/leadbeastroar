"""v3.7 §23 — demand_signal / apply_demand_signal acceptance tests.

Mirrors the §23.6 acceptance test verbatim:

  * A listing matching a profile's keywords + an enabled source produces
    exactly one demand_signal, evidence_text unedited.
  * A listing for a do-not-contact business produces no demand_signal.
  * kind="asking" only set when _is_explicit_request returns true.
  * Disabling a source stops new signals from it without touching
    existing rows.
  * An expired demand_signal is excluded from scoring until a fresh pass
    re-confirms it.
  * apply_demand_signal() never mutates ScoreState directly — it returns
    updated Facts.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from leadbeast.demand import (
    DEFAULT_TTL_DAYS,
    DemandSignal,
    _is_explicit_request,
    apply_demand_signal,
    detect_demand_signals,
)
from leadbeast.db.models import EvidenceState
from leadbeast.evidence.fold import ResolvedState
from leadbeast.scoring.engine import score


# ---------------------------------------------------------------------------
# detect_demand_signals — the M4 detector contract
# ---------------------------------------------------------------------------


_PROFILE = {
    "keywords": ["hiring", "licence renewal"],
    "enabled_sources": ["job_board", "permit"],
}


def test_keyword_match_from_enabled_source_produces_exactly_one_signal() -> None:
    sigs = detect_demand_signals(
        listing_text="Hiring plumbers in Albany",
        source="job_board",
        profile=_PROFILE,
    )
    assert len(sigs) == 1
    assert sigs[0].source == "job_board"


def test_evidence_text_is_verbatim() -> None:
    raw = "  Hiring plumbers!!  "
    sigs = detect_demand_signals(
        listing_text=raw,
        source="job_board",
        profile=_PROFILE,
    )
    assert sigs[0].evidence_text == raw  # no trim, no case fold


def test_do_not_contact_produces_no_signal() -> None:
    sigs = detect_demand_signals(
        listing_text="Hiring plumbers in Albany",
        source="job_board",
        profile=_PROFILE,
        do_not_contact=True,
    )
    assert sigs == []


def test_disabled_source_produces_no_signal() -> None:
    sigs = detect_demand_signals(
        listing_text="Hiring plumbers in Albany",
        source="program_list",  # not in enabled_sources
        profile=_PROFILE,
    )
    assert sigs == []


def test_asking_kind_only_for_explicit_requests() -> None:
    explicit = detect_demand_signals(
        listing_text="Hiring plumbers — urgently",
        source="job_board",
        profile=_PROFILE,
    )
    # "urgently" trips the explicit-request heuristic.
    assert explicit[0].kind == "asking"

    gap_only = detect_demand_signals(
        listing_text="licence renewal filed",
        source="permit",
        profile=_PROFILE,
    )
    # No "help/hiring/urgent/?" phrase → gap kind, not asking.
    assert gap_only[0].kind == "demand"


def test_is_explicit_request_handles_question_mark() -> None:
    assert _is_explicit_request("anyone?")
    assert _is_explicit_request("need plumbers")
    assert not _is_explicit_request("regular business update")


# ---------------------------------------------------------------------------
# apply_demand_signal — Facts folding
# ---------------------------------------------------------------------------


def _sig(kind: str = "asking", **overrides) -> DemandSignal:
    base = {
        "kind": kind,
        "source": "job_board",
        "evidence_text": "Hiring plumbers — urgently",
        "observed_at": datetime.now(UTC),
    }
    base.update(overrides)
    return DemandSignal(**base)


def test_apply_returns_new_facts_never_mutates() -> None:
    facts = ResolvedState()
    sig = _sig()

    new_facts = apply_demand_signal(facts, sig)

    assert facts is not new_facts
    assert facts.signals == {}  # input unchanged
    assert "asking_for_help" in new_facts.signals


def test_asking_kind_lands_under_asking_for_help() -> None:
    facts = apply_demand_signal(ResolvedState(), _sig(kind="asking"))
    assert "asking_for_help" in facts.signals
    assert facts.signals["asking_for_help"].state is EvidenceState.OBSERVED_YES


def test_non_asking_kind_lands_under_gap_signal_prefix() -> None:
    facts = apply_demand_signal(ResolvedState(), _sig(kind="visibility"))
    assert "gap_signal_visibility" in facts.signals


def test_expired_signal_is_dropped() -> None:
    old = datetime.now(UTC) - timedelta(days=DEFAULT_TTL_DAYS + 1)
    sig = _sig(observed_at=old)
    facts = apply_demand_signal(ResolvedState(), sig)
    assert facts.signals == {}


def test_fresher_signal_wins_when_same_name() -> None:
    older = _sig(observed_at=datetime.now(UTC) - timedelta(days=1), evidence_text="old")
    newer = _sig(observed_at=datetime.now(UTC), evidence_text="new")

    facts = apply_demand_signal(ResolvedState(), older)
    facts = apply_demand_signal(facts, newer)

    assert facts.signals["asking_for_help"].value == {
        "evidence_text": "new",
        "source": "job_board",
    }


# ---------------------------------------------------------------------------
# Scoring integration — asking_for_help and gap_signal_* contribute
# ---------------------------------------------------------------------------


def test_asking_for_help_contributes_to_score() -> None:
    baseline = score(ResolvedState(), pack_version="t").score
    facts = apply_demand_signal(ResolvedState(), _sig(kind="asking"))
    with_signal = score(facts, pack_version="t").score
    assert with_signal > baseline


def test_pack_can_override_asking_for_help_weight() -> None:
    facts = apply_demand_signal(ResolvedState(), _sig(kind="asking"))
    low = score(
        facts,
        pack_version="t",
        pack_weights={"timing": {"asking_for_help": 5}},
    ).score
    high = score(
        facts,
        pack_version="t",
        pack_weights={"timing": {"asking_for_help": 50}},
    ).score
    assert high > low


def test_unknown_gap_kind_still_scores_via_default() -> None:
    facts = apply_demand_signal(ResolvedState(), _sig(kind="novel_kind"))
    baseline = score(ResolvedState(), pack_version="t").score
    scored = score(facts, pack_version="t").score
    assert scored > baseline  # gap_signal_novel_kind picked up the default
