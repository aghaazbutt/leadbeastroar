"""Conversations: conversation_message table + enum.

Revision ID: 20261125_0004
Revises: 20261125_0003
Create Date: 2026-11-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261125_0004"
down_revision: str | None = "20261125_0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "CREATE TYPE conversation_direction AS ENUM ('INBOUND', 'OUTBOUND', 'NOTE')"
    )
    conv_dir = sa.Enum(
        "INBOUND", "OUTBOUND", "NOTE",
        name="conversation_direction", create_type=False,
    )
    op.create_table(
        "conversation_message",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "business_id",
            sa.dialects.postgresql.UUID(as_uuid=True),
            sa.ForeignKey("business.id"),
            nullable=False,
        ),
        sa.Column("direction", conv_dir, nullable=False),
        sa.Column("channel", sa.String(32), nullable=False, server_default="note"),
        sa.Column("subject", sa.String(300), nullable=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("sender", sa.String(200), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_conversation_message_business_id", "conversation_message", ["business_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_conversation_message_business_id", table_name="conversation_message")
    op.drop_table("conversation_message")
    op.execute("DROP TYPE IF EXISTS conversation_direction")
