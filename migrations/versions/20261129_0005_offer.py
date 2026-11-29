"""Offer table + Campaign.offer_id / area / size_band (Product Rule #1: offer-first).

Revision ID: 20261129_0005
Revises: 20261125_0004
Create Date: 2026-11-29
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "20261129_0005"
down_revision: str | None = "20261125_0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "offer",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("monthly_fee_cents", sa.Integer(), nullable=False),
        sa.Column("customer_value_low_cents", sa.Integer(), nullable=False),
        sa.Column("customer_value_high_cents", sa.Integer(), nullable=False),
        sa.Column("trade", sa.String(120), nullable=False, server_default="general"),
        sa.Column("preset_key", sa.String(64), nullable=True),
        sa.Column("service_fit_profile", JSONB(), nullable=False, server_default="{}"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("preset_key", name="uq_offer_preset_key"),
    )

    op.add_column(
        "campaign",
        sa.Column("offer_id", UUID(as_uuid=True), sa.ForeignKey("offer.id"), nullable=True),
    )
    op.add_column("campaign", sa.Column("area", sa.String(200), nullable=True))
    op.add_column(
        "campaign",
        sa.Column("size_band", sa.String(32), nullable=False, server_default="1-25"),
    )


def downgrade() -> None:
    op.drop_column("campaign", "size_band")
    op.drop_column("campaign", "area")
    op.drop_column("campaign", "offer_id")
    op.drop_table("offer")
