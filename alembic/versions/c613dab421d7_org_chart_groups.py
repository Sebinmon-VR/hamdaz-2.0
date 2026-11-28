"""org chart groups: departments with groups inside, a country per department, and a note

The real chart has two country charts under one CEO (UAE and India) and groups
inside departments (Technicians under Business Operations), so a team gains a
parent department, a country, and a note line. Columns on org_teams only.

Revision ID: c613dab421d7
Revises: ab149f82e6b1
Create Date: 2026-11-28 10:00:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = 'c613dab421d7'
down_revision: str | None = 'ab149f82e6b1'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('org_teams', sa.Column('parent_id', postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column('org_teams', sa.Column('office', sa.String(length=2), nullable=True))
    op.add_column('org_teams', sa.Column('note', sa.String(length=200), nullable=True))
    op.create_foreign_key(
        'org_teams_parent_id_fkey', 'org_teams', 'org_teams', ['parent_id'], ['id'],
        ondelete='SET NULL',
    )
    op.create_index('ix_org_teams_parent_id', 'org_teams', ['parent_id'])
    op.create_check_constraint('ck_org_teams_office', 'org_teams', "office IN ('AE', 'IN')")


def downgrade() -> None:
    op.drop_constraint('ck_org_teams_office', 'org_teams', type_='check')
    op.drop_index('ix_org_teams_parent_id', table_name='org_teams')
    op.drop_constraint('org_teams_parent_id_fkey', 'org_teams', type_='foreignkey')
    op.drop_column('org_teams', 'note')
    op.drop_column('org_teams', 'office')
    op.drop_column('org_teams', 'parent_id')
