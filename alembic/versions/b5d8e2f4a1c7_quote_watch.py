"""quote watch

Supplier quotes in the presales team's mailboxes: the settings (one row) and
one row per supplier mail looked at. Two new tables; nothing existing
changes. See app/quotewatch.

Applied as it stands on 2026-12-22; what came after (the prices and the
costing question) is d4f7a2c9e1b3.

Revision ID: b5d8e2f4a1c7
Revises: f2c6a9d4b8e1
Create Date: 2026-12-21 12:00:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = 'b5d8e2f4a1c7'
down_revision: str | None = 'f2c6a9d4b8e1'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'quote_watch_settings',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('enabled', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('use_model', sa.Boolean(), server_default=sa.text('true'), nullable=False),
        sa.Column('team_slug', sa.String(length=64), server_default=sa.text("'presales'"), nullable=False),
        sa.Column(
            'send_to', sa.String(length=320), server_default=sa.text("'sebin@hamdaz.com'"),
            nullable=False,
        ),
        sa.Column('watch_from', sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            'cursors', postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"), nullable=False,
        ),
        sa.Column('last_read_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.Column('updated_by_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['updated_by_id'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_table(
        'quote_watch_mails',
        sa.Column(
            'id', postgresql.UUID(as_uuid=True), server_default=sa.text('gen_random_uuid()'),
            nullable=False,
        ),
        sa.Column('message_key', sa.String(length=500), nullable=False),
        sa.Column('mailbox', sa.String(length=320), nullable=False),
        sa.Column('graph_message_id', sa.Text(), nullable=False),
        sa.Column(
            'mailboxes', postgresql.ARRAY(sa.String(length=320)),
            server_default=sa.text("'{}'::varchar[]"), nullable=False,
        ),
        sa.Column('conversation_id', sa.Text(), nullable=True),
        sa.Column('received_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('sender_email', sa.String(length=320), nullable=True),
        sa.Column('sender_name', sa.String(length=200), nullable=True),
        sa.Column('subject', sa.Text(), nullable=True),
        sa.Column(
            'attachment_names', postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"), nullable=False,
        ),
        sa.Column('web_link', sa.Text(), nullable=True),
        sa.Column('kind', sa.String(length=20), nullable=False),
        sa.Column('decided_by', sa.String(length=20), nullable=False),
        sa.Column('reason', sa.Text(), nullable=True),
        sa.Column('confidence', sa.Float(), nullable=True),
        sa.Column('supplier', sa.String(length=200), nullable=True),
        sa.Column('quote_ref', sa.String(length=120), nullable=True),
        sa.Column(
            'refs', postgresql.ARRAY(sa.Text()), server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
        sa.Column('matched_item_id', sa.String(length=64), nullable=True),
        sa.Column('match_method', sa.String(length=30), nullable=True),
        sa.Column('match_score', sa.Float(), nullable=True),
        sa.Column('match_reason', sa.Text(), nullable=True),
        sa.Column(
            'candidates', postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"), nullable=False,
        ),
        sa.Column('task', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('owner_email', sa.String(length=320), nullable=True),
        sa.Column(
            'model_cost_usd', sa.Numeric(precision=10, scale=6), server_default=sa.text('0'),
            nullable=False,
        ),
        sa.Column('backfill', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('notify', sa.Boolean(), server_default=sa.text('true'), nullable=False),
        sa.Column('teams_sent_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('teams_to', sa.String(length=320), nullable=True),
        sa.Column('teams_error', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('message_key', name='uq_quote_watch_mails_message'),
    )
    op.create_index('ix_quote_watch_mails_received', 'quote_watch_mails', ['received_at'])
    op.create_index('ix_quote_watch_mails_kind', 'quote_watch_mails', ['kind'])


def downgrade() -> None:
    op.drop_index('ix_quote_watch_mails_kind', table_name='quote_watch_mails')
    op.drop_index('ix_quote_watch_mails_received', table_name='quote_watch_mails')
    op.drop_table('quote_watch_mails')
    op.drop_table('quote_watch_settings')
