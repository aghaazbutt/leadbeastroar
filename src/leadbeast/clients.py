"""v3.7 §s_client — Client Directory status derivation.

A business carries a client status if (and only if) it is linked to a
`customer_record`. Status is a read-only projection, never written to a
column, so the badge can't drift from the real deal data.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from leadbeast.db.models import ClientStatus, CustomerRecord

# v3.7 open decisions: new-customer window default = 30 days since won.
NEW_CUSTOMER_WINDOW_DAYS = 30
# Inactive if no billed activity for 90 days (§s_client).
INACTIVITY_WINDOW_DAYS = 90


def client_status_for_record(cr: CustomerRecord) -> ClientStatus:
    """Derive the status badge for one customer_record (no DB access)."""
    now = datetime.now(UTC)
    # Churn beats everything — if we have a churn reason or health=churned,
    # it's Inactive.
    if cr.churn_reason or cr.relationship_health_status == "churned":
        return ClientStatus.INACTIVE
    # Inactive if past the renewal window with no renewal.
    if (
        cr.next_renewal_date is not None
        and cr.next_renewal_date < now
        and cr.relationship_health_status not in {"delivering", "delivered"}
    ):
        return ClientStatus.INACTIVE
    # Inactive if no activity for a long window.
    if (
        cr.last_activity_at is not None
        and (now - cr.last_activity_at).days >= INACTIVITY_WINDOW_DAYS
    ):
        return ClientStatus.INACTIVE
    # New customer within the first N days after won.
    if (now - cr.won_at).days <= NEW_CUSTOMER_WINDOW_DAYS:
        return ClientStatus.NEW_CUSTOMER
    return ClientStatus.ACTIVE


def status_map_for_businesses(
    session: Session, business_ids: list[uuid.UUID]
) -> dict[uuid.UUID, ClientStatus]:
    """Bulk status lookup. Keys are only present for businesses linked to a
    customer_record — missing key means 'no badge'."""
    if not business_ids:
        return {}
    rows = session.execute(
        select(CustomerRecord).where(CustomerRecord.business_id.in_(business_ids))
    ).scalars().all()
    return {cr.business_id: client_status_for_record(cr) for cr in rows}


def status_for_business(
    session: Session, business_id: uuid.UUID
) -> ClientStatus | None:
    cr = session.execute(
        select(CustomerRecord).where(CustomerRecord.business_id == business_id)
    ).scalar_one_or_none()
    return client_status_for_record(cr) if cr is not None else None
