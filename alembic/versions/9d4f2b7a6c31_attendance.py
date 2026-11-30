"""attendance: workplaces, who works where and when, marks and excused days

A team's workplaces (pin, radius, office), each person's schedule at one
(weekdays, start and end time; an end before the start is a night shift),
one row per check-in or check-out (the phone's location at the tap, or a
manager's correction with a reason), and the days a manager excused.

Revision ID: 9d4f2b7a6c31
Revises: c613dab421d7
Create Date: 2026-11-30 12:00:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = '9d4f2b7a6c31'
down_revision: str | None = 'c613dab421d7'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _uuid(name: str, *, nullable: bool = True) -> sa.Column:
    return sa.Column(name, postgresql.UUID(as_uuid=True), nullable=nullable)


def _stamps() -> list[sa.Column]:
    return [
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        'attendance_sites',
        sa.Column('id', postgresql.UUID(as_uuid=True),
                  server_default=sa.text('gen_random_uuid()'), nullable=False),
        _uuid('team_id', nullable=False),
        sa.Column('name', sa.String(length=120), nullable=False),
        sa.Column('address', sa.Text(), nullable=True),
        sa.Column('latitude', sa.Float(), nullable=False),
        sa.Column('longitude', sa.Float(), nullable=False),
        sa.Column('radius_m', sa.Integer(), server_default=sa.text('200'), nullable=False),
        sa.Column('office', sa.String(length=2), server_default=sa.text("'AE'"),
                  nullable=False),
        sa.Column('outside_rule', sa.String(length=10), server_default=sa.text("'flag'"),
                  nullable=False),
        sa.Column('office_ips', sa.String(length=400), nullable=True),
        sa.Column('is_active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
        _uuid('created_by_id'),
        _uuid('updated_by_id'),
        *_stamps(),
        sa.CheckConstraint('radius_m BETWEEN 20 AND 5000', name='ck_attendance_site_radius'),
        sa.CheckConstraint("office IN ('AE', 'IN')", name='ck_attendance_site_office'),
        sa.CheckConstraint("outside_rule IN ('flag', 'refuse')", name='ck_attendance_site_rule'),
        sa.CheckConstraint('latitude BETWEEN -90 AND 90 AND longitude BETWEEN -180 AND 180',
                           name='ck_attendance_site_point'),
        sa.ForeignKeyConstraint(['team_id'], ['teams.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['created_by_id'], ['users.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['updated_by_id'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_attendance_sites_team_id', 'attendance_sites', ['team_id'])

    op.create_table(
        'attendance_schedules',
        sa.Column('id', postgresql.UUID(as_uuid=True),
                  server_default=sa.text('gen_random_uuid()'), nullable=False),
        _uuid('team_id', nullable=False),
        _uuid('user_id', nullable=False),
        _uuid('site_id', nullable=False),
        sa.Column('weekdays', postgresql.ARRAY(sa.SmallInteger()), nullable=False),
        sa.Column('starts_at', sa.Time(), nullable=False),
        sa.Column('ends_at', sa.Time(), nullable=False),
        sa.Column('grace_minutes', sa.Integer(), server_default=sa.text('10'), nullable=False),
        sa.Column('link_minutes_before', sa.Integer(), server_default=sa.text('0'),
                  nullable=False),
        sa.Column('valid_from', sa.Date(), nullable=True),
        sa.Column('valid_to', sa.Date(), nullable=True),
        sa.Column('note', sa.String(length=300), nullable=True),
        sa.Column('is_active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
        _uuid('created_by_id'),
        _uuid('updated_by_id'),
        *_stamps(),
        sa.CheckConstraint('ends_at <> starts_at', name='ck_attendance_schedule_times'),
        sa.CheckConstraint('grace_minutes BETWEEN 0 AND 240',
                           name='ck_attendance_schedule_grace'),
        sa.CheckConstraint('link_minutes_before BETWEEN 0 AND 120',
                           name='ck_attendance_schedule_link'),
        sa.CheckConstraint('valid_to IS NULL OR valid_from IS NULL OR valid_to >= valid_from',
                           name='ck_attendance_schedule_dates'),
        sa.ForeignKeyConstraint(['team_id'], ['teams.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['site_id'], ['attendance_sites.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['created_by_id'], ['users.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['updated_by_id'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_attendance_schedules_team_id', 'attendance_schedules', ['team_id'])
    op.create_index('ix_attendance_schedules_user_id', 'attendance_schedules', ['user_id'])
    op.create_index('ix_attendance_schedules_site_id', 'attendance_schedules', ['site_id'])
    op.create_index('ix_attendance_schedules_team_user', 'attendance_schedules',
                    ['team_id', 'user_id'])

    op.create_table(
        'attendance_marks',
        sa.Column('id', postgresql.UUID(as_uuid=True),
                  server_default=sa.text('gen_random_uuid()'), nullable=False),
        _uuid('user_id', nullable=False),
        _uuid('team_id', nullable=False),
        _uuid('schedule_id'),
        _uuid('site_id'),
        sa.Column('site_name', sa.String(length=120), nullable=False),
        sa.Column('work_date', sa.Date(), nullable=False),
        sa.Column('kind', sa.String(length=3), nullable=False),
        sa.Column('at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.Column('recorded_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.Column('source', sa.String(length=10), server_default=sa.text("'phone'"),
                  nullable=False),
        _uuid('added_by_id'),
        sa.Column('due_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('minutes_from_due', sa.Integer(), nullable=False),
        sa.Column('latitude', sa.Float(), nullable=True),
        sa.Column('longitude', sa.Float(), nullable=True),
        sa.Column('accuracy_m', sa.Float(), nullable=True),
        sa.Column('distance_m', sa.Float(), nullable=True),
        sa.Column('inside', sa.Boolean(), nullable=True),
        sa.Column('ip', sa.String(length=64), nullable=True),
        sa.Column('user_agent', sa.String(length=400), nullable=True),
        sa.Column('device', sa.String(length=64), nullable=True),
        sa.Column('flags', postgresql.JSONB(astext_type=sa.Text()),
                  server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column('note', sa.String(length=300), nullable=True),
        sa.CheckConstraint("kind IN ('in', 'out')", name='ck_attendance_mark_kind'),
        sa.CheckConstraint("source IN ('phone', 'manager')", name='ck_attendance_mark_source'),
        sa.CheckConstraint("source = 'manager' OR (latitude IS NOT NULL AND longitude IS NOT NULL "
                           "AND distance_m IS NOT NULL AND inside IS NOT NULL)",
                           name='ck_attendance_mark_phone_has_place'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['team_id'], ['teams.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['schedule_id'], ['attendance_schedules.id'],
                                ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['site_id'], ['attendance_sites.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['added_by_id'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('schedule_id', 'work_date', 'kind', name='uq_attendance_mark_once'),
    )
    op.create_index('ix_attendance_marks_user_day', 'attendance_marks', ['user_id', 'work_date'])
    op.create_index('ix_attendance_marks_team_day', 'attendance_marks', ['team_id', 'work_date'])
    # "Has this phone marked for anyone else": the shared-phone flag.
    op.create_index('ix_attendance_marks_device', 'attendance_marks', ['device'])

    op.create_table(
        'attendance_excuses',
        sa.Column('id', postgresql.UUID(as_uuid=True),
                  server_default=sa.text('gen_random_uuid()'), nullable=False),
        _uuid('schedule_id', nullable=False),
        _uuid('user_id', nullable=False),
        _uuid('team_id', nullable=False),
        sa.Column('work_date', sa.Date(), nullable=False),
        sa.Column('reason', sa.String(length=300), nullable=False),
        _uuid('added_by_id'),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.ForeignKeyConstraint(['schedule_id'], ['attendance_schedules.id'],
                                ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['team_id'], ['teams.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['added_by_id'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('schedule_id', 'work_date', name='uq_attendance_excuse_once'),
    )
    op.create_index('ix_attendance_excuses_team_day', 'attendance_excuses',
                    ['team_id', 'work_date'])


def downgrade() -> None:
    op.drop_index('ix_attendance_excuses_team_day', table_name='attendance_excuses')
    op.drop_table('attendance_excuses')
    op.drop_index('ix_attendance_marks_device', table_name='attendance_marks')
    op.drop_index('ix_attendance_marks_team_day', table_name='attendance_marks')
    op.drop_index('ix_attendance_marks_user_day', table_name='attendance_marks')
    op.drop_table('attendance_marks')
    op.drop_index('ix_attendance_schedules_team_user', table_name='attendance_schedules')
    op.drop_index('ix_attendance_schedules_site_id', table_name='attendance_schedules')
    op.drop_index('ix_attendance_schedules_user_id', table_name='attendance_schedules')
    op.drop_index('ix_attendance_schedules_team_id', table_name='attendance_schedules')
    op.drop_table('attendance_schedules')
    op.drop_index('ix_attendance_sites_team_id', table_name='attendance_sites')
    op.drop_table('attendance_sites')
