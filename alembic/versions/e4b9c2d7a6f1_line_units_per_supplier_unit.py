"""quote line: how many of its unit make one of the supplier's; cost to 8 places

A supplier priced a 1000 m roll (AED 32,830) and the line sells meters; the
cost was converted by hand and cut to the cent (6000155748, 26 Nov 2026).

Revision ID: e4b9c2d7a6f1
Revises: 7c80250c7c27
Create Date: 2026-11-26
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "e4b9c2d7a6f1"
down_revision: str | None = "7c80250c7c27"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "quote_request_items",
        sa.Column("units_per_supplier_unit", sa.Numeric(18, 4), nullable=True),
    )
    # Widening only: every stored cost keeps its value.
    op.alter_column(
        "quote_request_items",
        "cost_rate",
        type_=sa.Numeric(18, 8),
        existing_type=sa.Numeric(18, 4),
        existing_nullable=True,
    )


def downgrade() -> None:
    op.alter_column(
        "quote_request_items",
        "cost_rate",
        type_=sa.Numeric(18, 4),
        existing_type=sa.Numeric(18, 8),
        existing_nullable=True,
    )
    op.drop_column("quote_request_items", "units_per_supplier_unit")
