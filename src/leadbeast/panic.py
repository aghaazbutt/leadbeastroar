"""Panic watch rule engine (no AI) — v3.7 §18/§s_panic.

Three trigger types are supported:

  pressure   — classic min_score / class / rising crossing (unchanged).
  inactivity — Trigger A, "gone quiet": fires when a business has shown
               no activity for `watch.inactivity_threshold_days` days.
  new_trigger — Trigger B, "new registration, no digital presence":
                fires when a business was first seen within the last
                NEW_REGISTRATION_WINDOW_DAYS and is Class A (visibility gap).

Hysteresis (v3.7 audit #5): once a watch has fired at pressure P, it won't
re-fire until the current pressure has dipped ≥ HYSTERESIS_GAP below P
and then risen past min_score again. Stored in `watch.last_fired_pressure`.

Idempotency is per-(watch_id, dedupe_key). The dedupe_key is
`{event}:{business_id}` so inactivity and new_trigger alerts can co-exist
on the same business without colliding with a pressure alert.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from leadbeast.db.models import (
    Business,
    LeadClass,
    PanicAlert,
    PanicAlertStatus,
    PanicWatch,
    ScoreSnapshot,
)

# v3.7 open decisions (§s_tests):
NEW_REGISTRATION_WINDOW_DAYS = 30  # Trigger B
HYSTERESIS_GAP = 5                  # §s_panic audit #5

# v3.7 audit #5 — escalation ladder. Each tuple is
# (min_age_hours_to_enter_level, dwell_hours_at_prev_level). Hysteresis is
# the dwell: an alert must sit at level N-1 for at least `dwell_hours` before
# it is eligible to climb to level N, even if the age threshold is already
# past. This prevents multi-level jumps when the escalator runs infrequently
# (e.g. the first evaluation after a long pause).
ESCALATION_LADDER: tuple[tuple[int, int], ...] = (
    (0, 0),    # level 0 — just created
    (4, 1),    # level 1 — ≥ 4h old, dwelled ≥ 1h at level 0
    (24, 1),   # level 2 — ≥ 24h old, dwelled ≥ 1h at level 1
    (72, 1),   # level 3 — ≥ 72h old, dwelled ≥ 1h at level 2
)
ESCALATION_MAX_LEVEL = len(ESCALATION_LADDER) - 1

_LEAD_ORDER = {LeadClass.A: 4, LeadClass.B: 3, LeadClass.C: 2, LeadClass.D: 1}


def _match_reason(
    watch: PanicWatch, biz: Business, snap: ScoreSnapshot | None
) -> str:
    parts: list[str] = []
    if watch.city:
        parts.append(f"city={watch.city}")
    if watch.region:
        parts.append(f"region={watch.region}")
    if watch.category:
        parts.append(f"category={watch.category}")
    if watch.min_score is not None and snap is not None:
        parts.append(f"score {snap.score} ≥ {watch.min_score}")
    if watch.lead_class_at_least is not None and snap is not None:
        parts.append(
            f"class {snap.lead_class.value} ≥ {watch.lead_class_at_least.value}"
        )
    if not parts:
        parts.append("any business")
    return "; ".join(parts)


def _dedupe_key(event: str, biz_id) -> str:
    return f"{event}:{biz_id}"


def _passes_scope(watch: PanicWatch, biz: Business) -> bool:
    if watch.city and biz.city != watch.city:
        return False
    if watch.region and biz.region != watch.region:
        return False
    if watch.category and biz.category != watch.category:
        return False
    return True


def evaluate_watch(session: Session, watch: PanicWatch) -> int:
    """Run the watch once; create PanicAlert rows for new matches."""
    if not watch.enabled:
        return 0

    now = datetime.now(UTC)
    inserted = 0

    # Pre-fetch what dedupe keys this watch has already fired, so we skip in
    # one pass.
    existing_keys = set(
        session.execute(
            select(PanicAlert.dedupe_key).where(PanicAlert.watch_id == watch.id)
        ).scalars()
    )

    # ------------------------------------------------------------------
    # 1) Classic pressure/score/class match (unchanged, with hysteresis)
    # ------------------------------------------------------------------
    stmt = (
        select(Business, ScoreSnapshot)
        .outerjoin(ScoreSnapshot, ScoreSnapshot.business_id == Business.id)
    )
    if watch.city:
        stmt = stmt.where(Business.city == watch.city)
    if watch.region:
        stmt = stmt.where(Business.region == watch.region)
    if watch.category:
        stmt = stmt.where(Business.category == watch.category)
    if watch.min_score is not None:
        stmt = stmt.where(ScoreSnapshot.score >= watch.min_score)
    if watch.lead_class_at_least is not None:
        threshold = _LEAD_ORDER[watch.lead_class_at_least]
        wanted = [c.value for c, v in _LEAD_ORDER.items() if v >= threshold]
        stmt = stmt.where(ScoreSnapshot.lead_class.in_(wanted))

    # Hysteresis: only consider a pressure fire if we haven't already fired
    # above that level without dropping ≥ HYSTERESIS_GAP in between.
    hysteresis_floor: int | None = None
    if watch.last_fired_pressure is not None:
        hysteresis_floor = watch.last_fired_pressure - HYSTERESIS_GAP + 1
        # Must have dipped below (watch.last_fired_pressure - HYSTERESIS_GAP)
        # before being eligible — proxied here by refusing to re-fire while
        # current score is still >= that floor and we've already fired.

    highest_pressure_this_pass: int | None = None
    for biz, snap in session.execute(stmt).all():
        key = _dedupe_key("pressure", biz.id)
        if key in existing_keys:
            continue
        if snap is not None and hysteresis_floor is not None:
            if snap.score >= hysteresis_floor and snap.score <= (
                watch.last_fired_pressure or 100
            ):
                # No ≥5-point dip since the last fire — flap suppressed.
                continue
        session.add(
            PanicAlert(
                watch_id=watch.id,
                business_id=biz.id,
                reason=_match_reason(watch, biz, snap),
                event="pressure",
                pressure=snap.score if snap else None,
                direction="rising",
                dedupe_key=key,
                escalation_level_entered_at=now,
            )
        )
        existing_keys.add(key)
        inserted += 1
        if snap is not None and (
            highest_pressure_this_pass is None
            or snap.score > highest_pressure_this_pass
        ):
            highest_pressure_this_pass = snap.score

    if highest_pressure_this_pass is not None:
        watch.last_fired_pressure = highest_pressure_this_pass

    # ------------------------------------------------------------------
    # 2) Trigger A — "gone quiet" dormancy (v3.7 NEW)
    # ------------------------------------------------------------------
    if watch.inactivity_threshold_days and watch.inactivity_threshold_days > 0:
        cutoff = now - timedelta(days=watch.inactivity_threshold_days)
        # "No activity" proxy: Business.updated_at before cutoff, in scope.
        q = select(Business).where(Business.updated_at < cutoff)
        for biz in session.execute(q).scalars():
            if not _passes_scope(watch, biz):
                continue
            key = _dedupe_key("inactivity", biz.id)
            if key in existing_keys:
                continue
            session.add(
                PanicAlert(
                    watch_id=watch.id,
                    business_id=biz.id,
                    reason=(
                        f"gone quiet — no activity for "
                        f"≥ {watch.inactivity_threshold_days} days"
                    ),
                    event="inactivity",
                    aspect="demand_drop",
                    dedupe_key=key,
                    escalation_level_entered_at=now,
                )
            )
            existing_keys.add(key)
            inserted += 1

    # ------------------------------------------------------------------
    # 3) Trigger B — "new registration, no digital presence" (v3.7 NEW)
    # ------------------------------------------------------------------
    if watch.new_registration_watch:
        reg_cutoff = now - timedelta(days=NEW_REGISTRATION_WINDOW_DAYS)
        q = (
            select(Business, ScoreSnapshot)
            .outerjoin(ScoreSnapshot, ScoreSnapshot.business_id == Business.id)
            .where(Business.created_at >= reg_cutoff)
        )
        for biz, snap in session.execute(q).all():
            if not _passes_scope(watch, biz):
                continue
            # Class A gap = low or no website + no listing claim. Here we
            # approximate with "has snap AND lead_class == A", else skip.
            if snap is None or snap.lead_class != LeadClass.A:
                continue
            key = _dedupe_key("new_trigger", biz.id)
            if key in existing_keys:
                continue
            session.add(
                PanicAlert(
                    watch_id=watch.id,
                    business_id=biz.id,
                    reason=(
                        f"new registration ({(now - biz.created_at).days} days ago) "
                        f"with Class A visibility gap"
                    ),
                    event="new_trigger",
                    aspect="new_registration",
                    dedupe_key=key,
                    escalation_level_entered_at=now,
                )
            )
            existing_keys.add(key)
            inserted += 1

    watch.last_evaluated_at = now
    session.add(watch)
    if inserted:
        session.commit()
    else:
        session.flush()
    return inserted


def evaluate_all_watches(
    session: Session, watches: Iterable[PanicWatch] | None = None
) -> int:
    if watches is None:
        watches = list(
            session.execute(
                select(PanicWatch).where(PanicWatch.enabled.is_(True))
            ).scalars()
        )
    total = 0
    for w in watches:
        total += evaluate_watch(session, w)
    return total


def escalate_pending_alerts(
    session: Session, *, now: datetime | None = None
) -> int:
    """Walk all NEW alerts and bump their escalation level if eligible.

    See ESCALATION_LADDER for the thresholds. Escalation is monotonic — once
    an alert reaches level N it never drops back, even if ack'd and re-NEW'd
    (ack transitions out of NEW and freezes the level). Returns the number
    of alerts whose level changed.
    """
    now = now or datetime.now(UTC)
    bumped = 0

    pending = session.execute(
        select(PanicAlert).where(PanicAlert.status == PanicAlertStatus.NEW)
    ).scalars()

    for alert in pending:
        current = alert.escalation_level
        if current >= ESCALATION_MAX_LEVEL:
            continue

        # Backfill entered_at for rows that existed before this column (and
        # for freshly-created level-0 alerts).
        if alert.escalation_level_entered_at is None:
            alert.escalation_level_entered_at = alert.created_at

        age_hours = (now - alert.created_at).total_seconds() / 3600
        dwell_hours = (
            now - alert.escalation_level_entered_at
        ).total_seconds() / 3600

        # Only bump ONE level per pass. Hysteresis = both thresholds must be
        # satisfied: total age past next level's floor AND dwelled long
        # enough at the current level.
        next_level = current + 1
        age_floor, dwell_floor = ESCALATION_LADDER[next_level]
        if age_hours < age_floor:
            continue
        if dwell_hours < dwell_floor:
            continue

        alert.escalation_level = next_level
        alert.escalation_level_entered_at = now
        bumped += 1

    if bumped:
        session.commit()
    return bumped
