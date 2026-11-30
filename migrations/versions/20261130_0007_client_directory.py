"""v3.7 M11 customer_record (Client Directory).

Revision ID: 20261130_0007
Revises: 20261129_0006
Create Date: 2026-11-30
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "20261130_0007"
down_revision: str | None = "20261129_0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "customer_record",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "business_id", UUID(as_uuid=True),
            sa.ForeignKey("business.id"), nullable=False, unique=True,
        ),
        sa.Column("account_name", sa.String(200), nullable=False),
        sa.Column("service_bought", sa.String(200), nullable=True),
        sa.Column("value_cents", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "relationship_health_status",
            sa.String(32), nullable=False, server_default="delivering",
        ),
        sa.Column("churn_reason", sa.String(300), nullable=True),
        sa.Column(
            "won_at", sa.DateTime(timezone=True),
            nullable=False, server_default=sa.text("now()"),
        ),
        sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_renewal_date", sa.DateTime(timezone=True), nullable=True),
        sa.Column("documents", JSONB(), nullable=False, server_default="{}"),
        sa.Column("expansion_notes", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True),
            nullable=False, server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True),
            nullable=False, server_default=sa.text("now()"),
        ),
    )
    op.create_index("ix_customer_record_business_id", "customer_record", ["business_id"])


def downgrade() -> None:
    op.drop_index("ix_customer_record_business_id", table_name="customer_record")
    op.drop_table("customer_record")
