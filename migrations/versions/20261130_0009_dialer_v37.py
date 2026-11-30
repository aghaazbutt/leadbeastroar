"""v3.7 §25 Dialer Board — starred shortlist + scheduled callback.

Revision ID: 20261130_0009
Revises: 20261130_0008
Create Date: 2026-11-30
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261130_0009"
down_revision: str | None = "20261130_0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "call_task",
        sa.Column(
            "starred", sa.Boolean(),
            nullable=False, server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "call_task",
        sa.Column("callback_due", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "call_task",
        sa.Column(
            "needs_text_first", sa.Boolean(),
            nullable=False, server_default=sa.text("false"),
        ),
    )


def downgrade() -> None:
    op.drop_column("call_task", "needs_text_first")
    op.drop_column("call_task", "callback_due")
    op.drop_column("call_task", "starred")
