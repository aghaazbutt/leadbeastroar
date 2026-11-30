"""v3.7 §s_panic — Panic triggers (gone-quiet + new-registration) and hysteresis.

Revision ID: 20261130_0008
Revises: 20261130_0007
Create Date: 2026-11-30
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261130_0008"
down_revision: str | None = "20261130_0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # panic_watch gains the two v3.7 trigger fields + hysteresis memo.
    op.add_column(
        "panic_watch",
        sa.Column("inactivity_threshold_days", sa.Integer(), nullable=True),
    )
    op.add_column(
        "panic_watch",
        sa.Column(
            "new_registration_watch", sa.Boolean(),
            nullable=False, server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "panic_watch",
        sa.Column("last_fired_pressure", sa.Integer(), nullable=True),
    )

    # panic_alert gains event/aspect/pressure/direction/dedupe_key.
    op.add_column(
        "panic_alert",
        sa.Column(
            "event", sa.String(32),
            nullable=False, server_default="pressure",
        ),
    )
    op.add_column("panic_alert", sa.Column("aspect", sa.String(64), nullable=True))
    op.add_column("panic_alert", sa.Column("pressure", sa.Integer(), nullable=True))
    op.add_column("panic_alert", sa.Column("direction", sa.String(16), nullable=True))
    op.add_column(
        "panic_alert",
        sa.Column(
            "dedupe_key", sa.String(128),
            nullable=False, server_default="",
        ),
    )
    # Back-fill dedupe_key for existing rows = business_id string (classic
    # pressure-only behaviour) so we can swap the unique constraint safely.
    op.execute(
        "UPDATE panic_alert SET dedupe_key = business_id::text WHERE dedupe_key = ''"
    )

    # Swap the unique constraint from (watch_id, business_id) to
    # (watch_id, dedupe_key).
    op.drop_constraint("uq_alert_watch_business", "panic_alert", type_="unique")
    op.create_unique_constraint(
        "uq_alert_watch_dedupe", "panic_alert", ["watch_id", "dedupe_key"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_alert_watch_dedupe", "panic_alert", type_="unique")
    op.create_unique_constraint(
        "uq_alert_watch_business", "panic_alert", ["watch_id", "business_id"]
    )
    for col in ("dedupe_key", "direction", "pressure", "aspect", "event"):
        op.drop_column("panic_alert", col)
    for col in ("last_fired_pressure", "new_registration_watch", "inactivity_threshold_days"):
        op.drop_column("panic_watch", col)
