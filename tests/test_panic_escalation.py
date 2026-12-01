"""v3.7 audit #5 — Panic alert escalation ladder + hysteresis.

The ladder is 4 levels (0..3). Verifies:

  * a freshly-created alert sits at level 0
  * aging past the 4h threshold bumps to level 1 (one level per pass)
  * the dwell-time hysteresis prevents level-jumps on sparse evaluation
  * ack'd alerts are frozen (no further escalation)
  * level climbs are monotonic
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from leadbeast.db.models import (
    Base,
    Business,
    PanicAlert,
    PanicAlertStatus,
    PanicWatch,
)
from leadbeast.panic import ESCALATION_MAX_LEVEL, escalate_pending_alerts


@pytest.fixture()
def session() -> Session:
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    maker = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    with maker() as sess:
        yield sess


def _make_alert(session: Session, created_at: datetime) -> PanicAlert:
    watch = PanicWatch(name="t")
    biz = Business(name="X", normalized_name="x")
    session.add_all([watch, biz])
    session.commit()
    alert = PanicAlert(
        watch_id=watch.id,
        business_id=biz.id,
        reason="t",
        event="pressure",
        dedupe_key=f"pressure:{biz.id}",
        escalation_level_entered_at=created_at,
    )
    alert.created_at = created_at
    session.add(alert)
    session.commit()
    return alert


def test_new_alert_at_level_zero(session: Session) -> None:
    alert = _make_alert(session, datetime.now(UTC))
    assert alert.escalation_level == 0


def test_bumps_only_one_level_per_pass(session: Session) -> None:
    """An alert aged 100h with no prior evaluation should land at level 1,
    not jump straight to level 3 — hysteresis is dwell-based."""
    created = datetime.now(UTC) - timedelta(hours=100)
    alert = _make_alert(session, created)

    bumped = escalate_pending_alerts(session)
    assert bumped == 1
    session.refresh(alert)
    assert alert.escalation_level == 1


def test_dwell_hysteresis_blocks_immediate_second_bump(session: Session) -> None:
    """After bumping to level 1, the alert must dwell ≥ 1h before being
    eligible for level 2 — even though it's already old enough age-wise."""
    created = datetime.now(UTC) - timedelta(hours=100)
    alert = _make_alert(session, created)

    escalate_pending_alerts(session)  # -> level 1
    # Immediately try again — dwell_hours at level 1 is 0, so hysteresis blocks.
    bumped = escalate_pending_alerts(session)
    assert bumped == 0
    session.refresh(alert)
    assert alert.escalation_level == 1


def test_climbs_ladder_when_dwell_satisfied(session: Session) -> None:
    created = datetime.now(UTC) - timedelta(hours=100)
    alert = _make_alert(session, created)

    # First pass: 0 -> 1. Then simulate having been at level 1 for 2h.
    escalate_pending_alerts(session)
    alert.escalation_level_entered_at = datetime.now(UTC) - timedelta(hours=2)
    session.commit()
    bumped = escalate_pending_alerts(session)
    assert bumped == 1
    session.refresh(alert)
    assert alert.escalation_level == 2


def test_caps_at_max_level(session: Session) -> None:
    created = datetime.now(UTC) - timedelta(hours=500)
    alert = _make_alert(session, created)

    # Repeatedly walk the ladder, resetting dwell each time.
    for _ in range(ESCALATION_MAX_LEVEL + 2):
        alert.escalation_level_entered_at = datetime.now(UTC) - timedelta(hours=2)
        session.commit()
        escalate_pending_alerts(session)
    session.refresh(alert)
    assert alert.escalation_level == ESCALATION_MAX_LEVEL


def test_acknowledged_alerts_do_not_escalate(session: Session) -> None:
    created = datetime.now(UTC) - timedelta(hours=100)
    alert = _make_alert(session, created)
    alert.status = PanicAlertStatus.ACKNOWLEDGED
    session.commit()

    bumped = escalate_pending_alerts(session)
    assert bumped == 0
    session.refresh(alert)
    assert alert.escalation_level == 0


def test_fresh_alert_below_threshold_stays_at_zero(session: Session) -> None:
    alert = _make_alert(session, datetime.now(UTC) - timedelta(hours=1))
    escalate_pending_alerts(session)
    session.refresh(alert)
    assert alert.escalation_level == 0
