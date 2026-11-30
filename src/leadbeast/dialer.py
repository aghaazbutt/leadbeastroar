"""v3.7 §25 Dialer Board — operator-side call console.

Pure helpers that project database state into the view-model the
`/dialer/queue` page needs. Keeps the route function thin and makes
the derivation testable.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from leadbeast.db.models import (
    Business,
    CallOutcome,
    CallTask,
    CallTaskStatus,
    EvidenceEvent,
    EvidenceState,
    ScoreSnapshot,
)

# --- Heat label ---------------------------------------------------------

HEAT_BY_CLASS = {
    "A": ("Hot", "#dc2626"),      # red
    "B": ("Warm", "#d97706"),     # amber
    "C": ("Cool", "#2563eb"),     # blue
    "D": ("Pass", "#6b7280"),     # slate
}


def heat_label(class_letter: str | None) -> tuple[str, str]:
    """Return (label, hex-color) for the heat chip."""
    return HEAT_BY_CLASS.get(class_letter or "", ("—", "#94a3b8"))


# --- Visibility status row (SEO / GMB / AEO / GEO) ---------------------

_VIS_SIGNALS = [
    # label, evidence signal key, "positive" value, "negative" value
    ("SEO", "local_pack_rank", "Top-3", "Page 2+"),
    ("GMB (Google Business Profile)", "map_listing_claimed", "Claimed", "Unclaimed"),
    ("AEO (named by ChatGPT, etc.)", "named_by_ai_chat", "Named", "Not named"),
    ("GEO (Google AI Overview)", "named_in_ai_overview", "Named", "Not named"),
]


def visibility_status(evidence: list[EvidenceEvent]) -> list[dict[str, str]]:
    """Derive the four-column "this is what we're selling" row."""
    by_signal = {e.signal: e for e in evidence}
    out: list[dict[str, str]] = []
    for label, sig, pos, neg in _VIS_SIGNALS:
        ev = by_signal.get(sig)
        if ev is None:
            val = "Unknown"
            tone = "neutral"
        elif ev.state in (EvidenceState.OBSERVED_YES, EvidenceState.MANUALLY_VERIFIED):
            val = pos
            tone = "ok"
        elif ev.state in (EvidenceState.OBSERVED_NO, EvidenceState.NOT_DETECTED):
            val = neg
            tone = "gap"
        elif ev.state == EvidenceState.INFERRED:
            val = f"Inferred: {pos}"
            tone = "soft"
        else:
            val = "Unknown"
            tone = "neutral"
        out.append({"label": label, "value": val, "tone": tone})
    return out


# --- Business snapshot (8 tiles) ---------------------------------------


def business_snapshot(
    biz: Business, snap: ScoreSnapshot | None, evidence: list[EvidenceEvent]
) -> list[dict[str, str]]:
    """Eight-tile grid under the Visibility status card."""
    by_signal = {e.signal: e for e in evidence}

    # Chance they say yes — crude heuristic from score + confidence.
    chance_pct = ""
    if snap is not None:
        base = snap.score  # 0-100
        if snap.confidence.value == "high":
            chance_pct = f"{min(85, base - 5)}%"
        elif snap.confidence.value == "medium":
            chance_pct = f"{max(40, min(70, base - 10))}%"
        else:
            chance_pct = f"{max(30, min(55, base - 15))}%"

    missing_bits: list[str] = []
    for key, label in [
        ("own_website", "website"),
        ("map_listing_claimed", "GMB claim"),
        ("steady_customer_reviews", "recent reviews"),
        ("schema_on_site", "schema"),
    ]:
        ev = by_signal.get(key)
        if ev is None:
            continue
        if ev.state in (EvidenceState.OBSERVED_NO, EvidenceState.NOT_DETECTED):
            missing_bits.append(label)
    missing_str = ", ".join(missing_bits[:2]) or "—"

    # Best time to reach — heuristic by category.
    best_time = "Weekday mornings"
    if biz.category and any(k in biz.category.lower() for k in ("bar", "restaurant", "cafe")):
        best_time = "Tuesday afternoons"

    # Who to ask for — derive from email prefix if it looks like a name.
    who = "owner"
    if biz.email and "@" in biz.email:
        prefix = biz.email.split("@", 1)[0]
        if prefix and not any(x in prefix.lower() for x in ("info", "hello", "contact", "admin")):
            who = prefix.replace(".", " ").title() + ", owner"

    return [
        {"label": "Industry", "value": biz.category or "—"},
        {"label": "Employees", "value": str(biz.employee_count_est) if biz.employee_count_est else "—"},
        {"label": "Website", "value": (biz.website or "—")},
        {"label": "Score & Class", "value": (
            f"{snap.score} · Class {snap.lead_class.value}" if snap else "unscored"
        )},
        {"label": "Chance they say yes", "value": chance_pct or "—"},
        {"label": "What they're missing", "value": missing_str},
        {"label": "Best time to reach them", "value": best_time},
        {"label": "Who to ask for", "value": who},
    ]


# --- Call script -------------------------------------------------------


def call_script(biz: Business, snap: ScoreSnapshot | None) -> list[dict[str, str]]:
    """Four-step dialogue script, mocked from the business + class."""
    name = biz.name
    city = biz.city or "your area"
    cat = (biz.category or "your category").lower()
    pain = "doesn't show up on the first page for " + f'"{cat} near me"'
    return [
        {
            "heading": "1. Open with this",
            "body": (
                f"Hi, is this the owner at {name}? I'm calling because I noticed "
                f"{name} {pain} in {city} — got two minutes?"
            ),
        },
        {
            "heading": "2. If they ask 'why are you calling me?'",
            "body": (
                "I run a small service that helps local trades fix exactly that — "
                "happy to show you what I found, no pressure."
            ),
        },
        {
            "heading": "3. If they push back",
            "body": (
                "Totally fair — I'm not asking you to commit today, just want to "
                "show you the two biggest gaps I found. Takes five minutes."
            ),
        },
        {
            "heading": "4. Close the call",
            "body": (
                "Can I send over a one-page report today, and we grab 15 minutes "
                "Thursday to walk through it?"
            ),
        },
    ]


# --- Recent activity & call history ------------------------------------


def recent_activity(evidence: list[EvidenceEvent], limit: int = 5) -> list[dict[str, object]]:
    """Latest few evidence events, phrased for the Dialer page."""
    out: list[dict[str, object]] = []
    for ev in evidence[:limit]:
        if ev.state in (EvidenceState.OBSERVED_YES, EvidenceState.MANUALLY_VERIFIED):
            verb = "confirmed"
        elif ev.state in (EvidenceState.OBSERVED_NO, EvidenceState.NOT_DETECTED):
            verb = "flagged missing"
        elif ev.state == EvidenceState.INFERRED:
            verb = "inferred"
        else:
            verb = "checked"
        out.append({
            "label": f"{verb}: {ev.signal.replace('_', ' ')}",
            "observed_at": ev.observed_at,
        })
    return out


def call_history(session: Session, business_id: uuid.UUID) -> list[dict[str, object]]:
    """Prior call attempts against this business — reads the same call_task row
    (its note + outcome)."""
    # Only one active CallTask per business, but we also surface prior notes
    # from older runs. For v1 we just read the one row.
    task = session.execute(
        select(CallTask).where(CallTask.business_id == business_id)
    ).scalar_one_or_none()
    history: list[dict[str, object]] = []
    if task is not None and task.outcome is not None:
        history.append({
            "outcome": task.outcome.value.replace("_", " "),
            "note": task.note or "",
            "at": task.updated_at,
        })
    return history
