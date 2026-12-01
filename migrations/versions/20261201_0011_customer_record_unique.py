"""Consolidate customer_record.business_id to a single UNIQUE index.

Model declares `unique=True, index=True` on CustomerRecord.business_id —
SQLAlchemy collapses this into ONE unique index named
`ix_customer_record_business_id`. The original 0007 migration created
two artifacts instead: an auto-generated `customer_record_business_id_key`
unique constraint (from `unique=True` on the Column), plus a separate
non-unique index `ix_customer_record_business_id`. Alembic autogenerate
flags both the missing uniqueness and the redundant constraint.

This migration collapses the pair into the single unique index the
model expects.

Revision ID: 20261201_0011
Revises: 20261201_0010
Create Date: 2026-12-01
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "20261201_0011"
down_revision: str | None = "20261201_0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Drop the redundant auto-generated unique constraint (from the
    # inline `unique=True` on the column in 0007).
    op.drop_constraint(
        "customer_record_business_id_key", "customer_record", type_="unique"
    )
    # Replace the non-unique index with a unique one, matching the model.
    op.drop_index("ix_customer_record_business_id", table_name="customer_record")
    op.create_index(
        "ix_customer_record_business_id",
        "customer_record",
        ["business_id"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ix_customer_record_business_id", table_name="customer_record")
    op.create_index(
        "ix_customer_record_business_id",
        "customer_record",
        ["business_id"],
    )
    op.create_unique_constraint(
        "customer_record_business_id_key", "customer_record", ["business_id"]
    )
