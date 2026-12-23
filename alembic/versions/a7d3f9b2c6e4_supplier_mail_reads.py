"""supplier library: what came of each new quote mail

So a quote the watch finds is read for the library once. One new table;
nothing existing is changed.

Revision ID: a7d3f9b2c6e4
Revises: f6c1a9e4d7b2
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a7d3f9b2c6e4"
down_revision: str | None = "f6c1a9e4d7b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "supplier_mail_reads",
        sa.Column("message_key", sa.String(500), primary_key=True),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("tries", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("error", sa.Text()),
        sa.Column("cost_usd", sa.Numeric(10, 6), nullable=False, server_default=sa.text("0")),
        sa.Column("read_at", sa.DateTime(timezone=True)),
        sa.Column("next_try_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_table("supplier_mail_reads")
