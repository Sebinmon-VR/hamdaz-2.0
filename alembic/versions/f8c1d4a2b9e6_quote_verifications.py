"""quote verifications: a second check of the cost sheet against the supplier quotes

Our code recalculates every figure and Claude Haiku reads the supplier's own
documents beside the cost sheet. Each check is kept whole, so its report is
what was checked; who sent a quote on with mistakes open is kept on it.

Revision ID: f8c1d4a2b9e6
Revises: c7d2e9a4b1f3
Create Date: 2026-11-30 16:00:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = 'f8c1d4a2b9e6'
down_revision: str | None = 'c7d2e9a4b1f3'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'quote_verifications',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True,
                  server_default=sa.text('gen_random_uuid()')),
        sa.Column('request_id', postgresql.UUID(as_uuid=True),
                  sa.ForeignKey('quote_requests.id', ondelete='CASCADE'), nullable=False),
        sa.Column('revision', sa.Integer(), nullable=False, server_default=sa.text('1')),
        sa.Column('fingerprint', sa.String(64), nullable=False),
        sa.Column('verdict', sa.String(20), nullable=False),
        sa.Column('summary', sa.Text(), nullable=False),
        sa.Column('checks', postgresql.JSONB(), nullable=False),
        sa.Column('findings', postgresql.JSONB(), nullable=False),
        sa.Column('figures', postgresql.JSONB(), nullable=False),
        sa.Column('ai_summary', sa.Text(), nullable=True),
        sa.Column('ai_model', sa.String(120), nullable=True),
        sa.Column('ai_note', sa.Text(), nullable=True),
        sa.Column('cost_usd', sa.Numeric(12, 6), nullable=False, server_default=sa.text('0')),
        sa.Column('checked_by_id', postgresql.UUID(as_uuid=True),
                  sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('sent_anyway_by_id', postgresql.UUID(as_uuid=True),
                  sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('sent_anyway_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('emailed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('emailed_to', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text('now()')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text('now()')),
    )
    op.create_index('ix_quote_verifications_request', 'quote_verifications',
                    ['request_id', 'created_at'])


def downgrade() -> None:
    op.drop_index('ix_quote_verifications_request', table_name='quote_verifications')
    op.drop_table('quote_verifications')
