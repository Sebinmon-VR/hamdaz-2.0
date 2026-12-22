"""quote watch: a found quote's prices, and the costing question in Teams

Four columns on quote_watch_mails (the prices read off a quote and their
check) and one new table, quote_watch_asks (each "make the costing from these
quotes?" asked in Teams, and what came of it). Nothing existing changes. See
app/quotewatch/offers.py, asks.py and costing.py.

Revision ID: d4f7a2c9e1b3
Revises: b5d8e2f4a1c7
Create Date: 2026-12-22 12:00:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = 'd4f7a2c9e1b3'
down_revision: str | None = 'b5d8e2f4a1c7'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('quote_watch_mails', sa.Column('offer_state', sa.String(length=20), nullable=True))
    op.add_column(
        'quote_watch_mails',
        sa.Column('offer', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column('quote_watch_mails', sa.Column('offer_error', sa.Text(), nullable=True))
    op.add_column(
        'quote_watch_mails', sa.Column('offer_read_at', sa.DateTime(timezone=True), nullable=True)
    )

    op.create_table(
        'quote_watch_asks',
        sa.Column(
            'id', postgresql.UUID(as_uuid=True), server_default=sa.text('gen_random_uuid()'),
            nullable=False,
        ),
        sa.Column('item_id', sa.String(length=64), nullable=False),
        sa.Column('task', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('asked_to', sa.String(length=320), nullable=False),
        sa.Column('owner_email', sa.String(length=320), nullable=True),
        sa.Column('chat_id', sa.Text(), nullable=True),
        sa.Column('teams_message_id', sa.Text(), nullable=True),
        sa.Column(
            'options', postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"), nullable=False,
        ),
        sa.Column('proposed', sa.Integer(), nullable=True),
        sa.Column('state', sa.String(length=20), server_default=sa.text("'asked'"), nullable=False),
        sa.Column('choice', sa.Integer(), nullable=True),
        sa.Column('margin_percent', sa.Numeric(precision=6, scale=3), nullable=True),
        sa.Column('answer', sa.Text(), nullable=True),
        sa.Column('answered_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('quote_request_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('result', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('built_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['quote_request_id'], ['quote_requests.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_quote_watch_asks_to_state', 'quote_watch_asks', ['asked_to', 'state'])
    op.create_index('ix_quote_watch_asks_item', 'quote_watch_asks', ['item_id'])


def downgrade() -> None:
    op.drop_index('ix_quote_watch_asks_item', table_name='quote_watch_asks')
    op.drop_index('ix_quote_watch_asks_to_state', table_name='quote_watch_asks')
    op.drop_table('quote_watch_asks')
    op.drop_column('quote_watch_mails', 'offer_read_at')
    op.drop_column('quote_watch_mails', 'offer_error')
    op.drop_column('quote_watch_mails', 'offer')
    op.drop_column('quote_watch_mails', 'offer_state')
