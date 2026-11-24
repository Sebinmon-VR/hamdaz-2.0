"""hr calendar: holidays and notices, and who has had the pop-up

HR's holidays and notices, each for everyone or for one office (UAE / India),
with the day it starts showing on dashboards; and one row per person per entry
once they have had its pop-up.

Revision ID: 7c80250c7c27
Revises: c8f2a6d4e1b9
Create Date: 2026-11-24 12:00:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = '7c80250c7c27'
down_revision: str | None = 'c8f2a6d4e1b9'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'hr_calendar_entries',
        sa.Column('id', postgresql.UUID(as_uuid=True),
                  server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('kind', sa.String(length=10), nullable=False),
        sa.Column('title', sa.String(length=200), nullable=False),
        sa.Column('starts_on', sa.Date(), nullable=False),
        sa.Column('ends_on', sa.Date(), nullable=False),
        sa.Column('details', sa.Text(), nullable=True),
        sa.Column('office', sa.String(length=3), server_default='all', nullable=False),
        sa.Column('show_from', sa.Date(), nullable=False),
        sa.Column('popup', sa.Boolean(), server_default=sa.text('true'), nullable=False),
        sa.Column('created_by_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('updated_by_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.CheckConstraint('ends_on >= starts_on', name='ck_hr_calendar_dates_ordered'),
        sa.CheckConstraint("kind IN ('holiday', 'notice')", name='ck_hr_calendar_kind'),
        sa.CheckConstraint("office IN ('all', 'AE', 'IN')", name='ck_hr_calendar_office'),
        sa.ForeignKeyConstraint(['created_by_id'], ['users.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['updated_by_id'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_hr_calendar_window', 'hr_calendar_entries', ['show_from', 'ends_on'])
    op.create_index('ix_hr_calendar_starts', 'hr_calendar_entries', ['starts_on'])

    op.create_table(
        'hr_calendar_seen',
        sa.Column('entry_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('seen_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.ForeignKeyConstraint(['entry_id'], ['hr_calendar_entries.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('entry_id', 'user_id'),
    )


def downgrade() -> None:
    op.drop_table('hr_calendar_seen')
    op.drop_index('ix_hr_calendar_starts', table_name='hr_calendar_entries')
    op.drop_index('ix_hr_calendar_window', table_name='hr_calendar_entries')
    op.drop_table('hr_calendar_entries')
