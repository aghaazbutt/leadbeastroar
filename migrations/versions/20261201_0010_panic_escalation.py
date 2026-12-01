"""v3.7 audit #5 — Panic alert escalation ladder + hysteresis.

Revision ID: 20261201_0010
Revises: 20261130_0009
Create Date: 2026-12-01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261201_0010"
down_revision: str | None = "20261130_0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "panic_alert",
        sa.Column(
            "escalation_level", sa.Integer(),
            nullable=False, server_default="0",
        ),
    )
    op.add_column(
        "panic_alert",
        sa.Column(
            "escalation_level_entered_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )
    # Index to sort inbox by urgency.
    op.create_index(
        "ix_panic_alert_escalation",
        "panic_alert",
        ["escalation_level", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_panic_alert_escalation", table_name="panic_alert")
    op.drop_column("panic_alert", "escalation_level_entered_at")
    op.drop_column("panic_alert", "escalation_level")
