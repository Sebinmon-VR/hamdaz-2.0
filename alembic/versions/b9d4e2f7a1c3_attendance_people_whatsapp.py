"""attendance people: staff without an account, WhatsApp numbers, personal links

Site staff with no Microsoft account are added by a manager on the team page;
their schedules, marks and excused days point at ``attendance_people`` instead
of ``users``. Account holders get a row there only for their WhatsApp number
and personal link. Every existing row keeps its user; nothing is moved.

Revision ID: b9d4e2f7a1c3
Revises: f8c1d4a2b9e6
Create Date: 2026-12-01 10:00:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = 'b9d4e2f7a1c3'
down_revision: str | None = 'f8c1d4a2b9e6'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.create_table(
        'attendance_people',
        sa.Column('id', UUID, primary_key=True, server_default=sa.text('gen_random_uuid()')),
        sa.Column('team_id', UUID, sa.ForeignKey('teams.id', ondelete='CASCADE'), nullable=True),
        sa.Column('user_id', UUID, sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=True),
        sa.Column('name', sa.String(200), nullable=True),
        sa.Column('whatsapp', sa.String(20), nullable=True),
        sa.Column('link_version', sa.Integer(), nullable=False, server_default=sa.text('1')),
        sa.Column('link_device', sa.String(64), nullable=True),
        sa.Column('link_device_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.text('true')),
        sa.Column('created_by_id', UUID, sa.ForeignKey('users.id', ondelete='SET NULL'),
                  nullable=True),
        sa.Column('updated_by_id', UUID, sa.ForeignKey('users.id', ondelete='SET NULL'),
                  nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text('now()')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text('now()')),
        sa.CheckConstraint('user_id IS NOT NULL OR (name IS NOT NULL AND team_id IS NOT NULL)',
                           name='ck_attendance_person_who'),
        sa.UniqueConstraint('user_id', name='uq_attendance_person_user'),
    )
    op.create_index('ix_attendance_people_team', 'attendance_people', ['team_id'])

    for table, check in (
        ('attendance_schedules', 'ck_attendance_schedule_who'),
        ('attendance_marks', 'ck_attendance_mark_who'),
        ('attendance_excuses', 'ck_attendance_excuse_who'),
    ):
        op.add_column(table, sa.Column(
            'person_id', UUID,
            sa.ForeignKey('attendance_people.id', ondelete='CASCADE'), nullable=True))
        op.alter_column(table, 'user_id', existing_type=UUID, nullable=True)
        op.create_check_constraint(check, table, '(user_id IS NULL) <> (person_id IS NULL)')
    op.create_index('ix_attendance_schedules_person_id', 'attendance_schedules', ['person_id'])
    op.create_index('ix_attendance_marks_person_day', 'attendance_marks',
                    ['person_id', 'work_date'])


def downgrade() -> None:
    op.drop_index('ix_attendance_marks_person_day', table_name='attendance_marks')
    op.drop_index('ix_attendance_schedules_person_id', table_name='attendance_schedules')
    for table, check in (
        ('attendance_excuses', 'ck_attendance_excuse_who'),
        ('attendance_marks', 'ck_attendance_mark_who'),
        ('attendance_schedules', 'ck_attendance_schedule_who'),
    ):
        op.execute(f"DELETE FROM {table} WHERE user_id IS NULL")
        op.drop_constraint(check, table, type_='check')
        op.alter_column(table, 'user_id', existing_type=UUID, nullable=False)
        op.drop_column(table, 'person_id')
    op.drop_index('ix_attendance_people_team', table_name='attendance_people')
    op.drop_table('attendance_people')
