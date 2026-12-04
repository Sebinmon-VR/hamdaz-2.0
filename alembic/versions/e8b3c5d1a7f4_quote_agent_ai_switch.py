"""quote agent: a second switch, typed messages understood by a text model

Off by default: the agent keeps to its own rules until a super admin switches
AI on at Admin > Quote agent.

Revision ID: e8b3c5d1a7f4
Revises: d4f7a2c9e1b5
Create Date: 2026-12-04 15:00:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = 'e8b3c5d1a7f4'
down_revision: str | None = 'd4f7a2c9e1b5'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'quote_agent_settings',
        sa.Column('ai_enabled', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    )


def downgrade() -> None:
    op.drop_column('quote_agent_settings', 'ai_enabled')
