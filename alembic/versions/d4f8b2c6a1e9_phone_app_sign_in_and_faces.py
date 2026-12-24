"""phone app: signed-in phones, face codes and employee IDs for attendance

Three new tables, nothing existing changed: ``app_sessions`` (a phone signed in
with Microsoft or by face, app/auth/phone.py), ``attendance_faces`` (one face
code per person, app/attendance/faces.py) and ``attendance_logins`` (one
employee ID and PIN per person, app/attendance/ids.py).

Revision ID: d4f8b2c6a1e9
Revises: a7d3f9b2c6e4
Create Date: 2026-12-23 14:00:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = 'd4f8b2c6a1e9'
down_revision: str | None = 'a7d3f9b2c6e4'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _base() -> list[sa.Column]:
    return [
        sa.Column('id', postgresql.UUID(as_uuid=True), server_default=sa.text('gen_random_uuid()'),
                  nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.PrimaryKeyConstraint('id'),
    ]


def upgrade() -> None:
    op.create_table(
        'app_sessions',
        *_base(),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('phone', sa.String(length=120), nullable=True),
        sa.Column('device', sa.String(length=64), nullable=True),
        sa.Column('by_face', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('last_used_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    )
    op.create_index('ix_app_sessions_user_id', 'app_sessions', ['user_id'])
    op.create_index('ix_app_sessions_device', 'app_sessions', ['device'])
    op.create_table(
        'attendance_faces',
        *_base(),
        sa.Column('person_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('code', sa.LargeBinary(), nullable=False),
        sa.Column('scan', sa.LargeBinary(), nullable=True),
        sa.Column('scanned_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('phone', sa.String(length=64), nullable=True),
        sa.Column('org_person_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('agreed_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('added_by_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.ForeignKeyConstraint(['person_id'], ['attendance_people.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['org_person_id'], ['org_people.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['added_by_id'], ['users.id'], ondelete='SET NULL'),
        sa.UniqueConstraint('person_id', name='uq_attendance_face_person'),
    )
    op.create_table(
        'attendance_logins',
        *_base(),
        sa.Column('person_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('uid', sa.String(length=24), nullable=False),
        sa.Column('uid_key', sa.String(length=24), nullable=False),
        sa.Column('pin', sa.LargeBinary(), nullable=False),
        sa.Column('starting', sa.Boolean(), server_default=sa.text('true'), nullable=False),
        sa.Column('pin_set_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('failed', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('wait_until', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('added_by_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.ForeignKeyConstraint(['person_id'], ['attendance_people.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['added_by_id'], ['users.id'], ondelete='SET NULL'),
        sa.UniqueConstraint('person_id', name='uq_attendance_login_person'),
        sa.UniqueConstraint('uid_key', name='uq_attendance_login_uid'),
    )


def downgrade() -> None:
    op.drop_table('attendance_logins')
    op.drop_table('attendance_faces')
    op.drop_index('ix_app_sessions_device', table_name='app_sessions')
    op.drop_index('ix_app_sessions_user_id', table_name='app_sessions')
    op.drop_table('app_sessions')
