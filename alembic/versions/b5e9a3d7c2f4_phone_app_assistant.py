"""phone app: the assistant's conversations

One new table, nothing existing changed: ``app_assistant_messages``, each
person's conversation with the assistant in the phone app
(app/mobile/assistant.py).

Revision ID: b5e9a3d7c2f4
Revises: d4f8b2c6a1e9
Create Date: 2026-12-28 10:00:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = 'b5e9a3d7c2f4'
down_revision: str | None = 'd4f8b2c6a1e9'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'app_assistant_messages',
        sa.Column('id', postgresql.UUID(as_uuid=True), server_default=sa.text('gen_random_uuid()'),
                  nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.Column('n', sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('author', sa.String(length=10), nullable=False),
        sa.Column('text', sa.Text(), server_default='', nullable=False),
        sa.Column('state', sa.String(length=10), server_default='done', nullable=False),
        sa.Column('doing', sa.String(length=200), nullable=True),
        sa.Column('rows', postgresql.JSONB(), nullable=True),
        sa.Column('plan', postgresql.JSONB(), nullable=True),
        sa.Column('answer', sa.String(length=5), nullable=True),
        sa.Column('client_id', sa.String(length=40), nullable=True),
        sa.Column('written_by', sa.String(length=120), nullable=True),
        sa.Column('took_ms', sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    )
    op.create_index('ix_app_assistant_messages_user_n', 'app_assistant_messages',
                    ['user_id', 'n'])
    op.create_index('uq_app_assistant_messages_working', 'app_assistant_messages', ['user_id'],
                    unique=True, postgresql_where=sa.text("state = 'working'"))
    op.create_index('uq_app_assistant_messages_sent', 'app_assistant_messages',
                    ['user_id', 'client_id'], unique=True)


def downgrade() -> None:
    op.drop_table('app_assistant_messages')
