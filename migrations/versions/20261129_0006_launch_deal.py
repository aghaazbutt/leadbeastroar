"""M17 Launch + M20 Deal tables + their enums.

Revision ID: 20261129_0006
Revises: 20261129_0005
Create Date: 2026-11-29
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "20261129_0006"
down_revision: str | None = "20261129_0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "CREATE TYPE launch_status AS ENUM ('PLANNING','RUNNING','MEASURED','GRADUATED','STALLED')"
    )
    op.execute(
        "CREATE TYPE deal_stage AS ENUM ('LEAD','QUOTED','AGREED','INVOICED','DELIVERED','NEXT_SALE','LOST')"
    )
    launch_status = sa.Enum(
        "PLANNING", "RUNNING", "MEASURED", "GRADUATED", "STALLED",
        name="launch_status", create_type=False,
    )
    deal_stage = sa.Enum(
        "LEAD", "QUOTED", "AGREED", "INVOICED", "DELIVERED", "NEXT_SALE", "LOST",
        name="deal_stage", create_type=False,
    )

    op.create_table(
        "launch",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "campaign_id", UUID(as_uuid=True),
            sa.ForeignKey("campaign.id"), nullable=False, unique=True,
        ),
        sa.Column("status", launch_status, nullable=False, server_default="PLANNING"),
        sa.Column("target_contacts", sa.Integer(), nullable=False, server_default="20"),
        sa.Column("target_wins", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("measured_rates", JSONB(), nullable=False, server_default="{}"),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("measured_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("graduated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
    )

    op.create_table(
        "deal",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "business_id", UUID(as_uuid=True),
            sa.ForeignKey("business.id"), nullable=False,
        ),
        sa.Column(
            "campaign_id", UUID(as_uuid=True),
            sa.ForeignKey("campaign.id"), nullable=True,
        ),
        sa.Column(
            "offer_id", UUID(as_uuid=True),
            sa.ForeignKey("offer.id"), nullable=True,
        ),
        sa.Column("stage", deal_stage, nullable=False, server_default="LEAD"),
        sa.Column("quote_cents", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("agreement_date", sa.DateTime(timezone=True), nullable=True),
        sa.Column("invoice_date", sa.DateTime(timezone=True), nullable=True),
        sa.Column("delivered_date", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_sale_due", sa.DateTime(timezone=True), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("lost_reason", sa.String(300), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
    )
    op.create_index("ix_deal_business_id", "deal", ["business_id"])
    op.create_index("ix_deal_campaign_id", "deal", ["campaign_id"])
    op.create_index("ix_deal_stage", "deal", ["stage"])


def downgrade() -> None:
    op.drop_index("ix_deal_stage", table_name="deal")
    op.drop_index("ix_deal_campaign_id", table_name="deal")
    op.drop_index("ix_deal_business_id", table_name="deal")
    op.drop_table("deal")
    op.drop_table("launch")
    op.execute("DROP TYPE IF EXISTS deal_stage")
    op.execute("DROP TYPE IF EXISTS launch_status")
