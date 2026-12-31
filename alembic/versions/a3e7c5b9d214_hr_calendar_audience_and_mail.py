"""hr calendar: selected teams and people, and email once per person

An entry can now be for chosen teams and chosen people (office 'selected')
besides everyone or one office, and can be mailed. One row per person mailed,
written before the mail goes, so nobody is mailed twice.

Built on f2c6a9d4b8e1 (the last migration applied), not on the unpushed
c9e4b7a2d635: while both exist there are two heads — `alembic upgrade heads`.

Revision ID: a3e7c5b9d214
Revises: f2c6a9d4b8e1
Create Date: 2026-12-19 12:00:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = 'a3e7c5b9d214'
down_revision: str | None = 'f2c6a9d4b8e1'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        'hr_calendar_entries', 'office',
        type_=sa.String(length=10), existing_type=sa.String(length=3),
        existing_nullable=False, existing_server_default='all',
    )
    op.drop_constraint('ck_hr_calendar_office', 'hr_calendar_entries', type_='check')
    op.create_check_constraint(
        'ck_hr_calendar_office', 'hr_calendar_entries',
        "office IN ('all', 'AE', 'IN', 'selected')",
    )
    # Off for every entry already there: adding the column mails nobody.
    op.add_column(
        'hr_calendar_entries',
        sa.Column('email', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    )
    op.create_table(
        'hr_calendar_teams',
        sa.Column('entry_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('team_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(['entry_id'], ['hr_calendar_entries.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['team_id'], ['teams.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('entry_id', 'team_id'),
    )
    op.create_table(
        'hr_calendar_people',
        sa.Column('entry_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(['entry_id'], ['hr_calendar_entries.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('entry_id', 'user_id'),
    )
    op.create_table(
        'hr_calendar_mailed',
        sa.Column('entry_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('email', sa.String(length=320), nullable=False),
        sa.Column('mailed_at', sa.DateTime(timezone=True),
                  server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['entry_id'], ['hr_calendar_entries.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('entry_id', 'user_id'),
    )


def downgrade() -> None:
    op.drop_table('hr_calendar_mailed')
    op.drop_table('hr_calendar_people')
    op.drop_table('hr_calendar_teams')
    op.drop_column('hr_calendar_entries', 'email')
    op.execute("DELETE FROM hr_calendar_entries WHERE office = 'selected'")
    op.drop_constraint('ck_hr_calendar_office', 'hr_calendar_entries', type_='check')
    op.create_check_constraint(
        'ck_hr_calendar_office', 'hr_calendar_entries', "office IN ('all', 'AE', 'IN')"
    )
    op.alter_column(
        'hr_calendar_entries', 'office',
        type_=sa.String(length=3), existing_type=sa.String(length=10),
        existing_nullable=False, existing_server_default='all',
    )
