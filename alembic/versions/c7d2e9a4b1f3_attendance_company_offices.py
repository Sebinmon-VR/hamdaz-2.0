"""attendance company offices: workplaces for every team, pin optional until switched on

A workplace with no team is a company office every team can schedule people
at (administrators keep it). Its pin may be left empty while it is being
added; the database refuses one switched on without a pin.

Revision ID: c7d2e9a4b1f3
Revises: b3e8f1a5c207
Create Date: 2026-11-30 12:40:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = 'c7d2e9a4b1f3'
down_revision: str | None = 'b3e8f1a5c207'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column('attendance_sites', 'team_id', existing_type=postgresql.UUID(as_uuid=True),
                    nullable=True)
    op.alter_column('attendance_sites', 'latitude', existing_type=sa.Float(), nullable=True)
    op.alter_column('attendance_sites', 'longitude', existing_type=sa.Float(), nullable=True)
    op.create_check_constraint('ck_attendance_site_pin_pair', 'attendance_sites',
                               '(latitude IS NULL) = (longitude IS NULL)')
    op.create_check_constraint('ck_attendance_site_on_has_pin', 'attendance_sites',
                               'NOT is_active OR latitude IS NOT NULL')


def downgrade() -> None:
    # Fails while a company office or a workplace without a pin exists, which
    # is the honest answer: the old shape has no room for either.
    op.drop_constraint('ck_attendance_site_on_has_pin', 'attendance_sites', type_='check')
    op.drop_constraint('ck_attendance_site_pin_pair', 'attendance_sites', type_='check')
    op.alter_column('attendance_sites', 'longitude', existing_type=sa.Float(), nullable=False)
    op.alter_column('attendance_sites', 'latitude', existing_type=sa.Float(), nullable=False)
    op.alter_column('attendance_sites', 'team_id', existing_type=postgresql.UUID(as_uuid=True),
                    nullable=False)
