"""quote agent settings: the agent on the quote page, on or off for everyone

One row, switched on the admin page "Quote agent" by a super admin. No row
reads as on; switched off, the quote page shows neither "Fill with the agent"
nor the agent's icon, and nothing else on a quote changes.

Revision ID: d4f7a2c9e1b5
Revises: c6e1a8d3f2b7
Create Date: 2026-12-04 12:00:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = 'd4f7a2c9e1b5'
down_revision: str | None = 'c6e1a8d3f2b7'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.create_table(
        'quote_agent_settings',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('enabled', sa.Boolean(), server_default=sa.text('true'), nullable=False),
        sa.Column('updated_by_id', UUID, nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True),
                  server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True),
                  server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['updated_by_id'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )


def downgrade() -> None:
    op.drop_table('quote_agent_settings')
