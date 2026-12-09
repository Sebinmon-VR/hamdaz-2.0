"""website enquiries: a bin (deleted_at, deleted_by_id)

Deleting an enquiry puts it in the bin rather than removing it: it leaves the
list and Teams, and can be restored with its status as it was. The four new
statuses (quoted, follow_up, not_a_fit, duplicate) need nothing here: the
status column is text.

Revision ID: f2c6a9d4b8e1
Revises: e8b3c5d1a7f4
Create Date: 2026-12-04 17:00:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = 'f2c6a9d4b8e1'
down_revision: str | None = 'e8b3c5d1a7f4'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'website_enquiries',
        sa.Column('deleted_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        'website_enquiries',
        sa.Column('deleted_by_id', postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        'fk_website_enquiries_deleted_by_id_users', 'website_enquiries', 'users',
        ['deleted_by_id'], ['id'], ondelete='SET NULL',
    )


def downgrade() -> None:
    op.drop_constraint(
        'fk_website_enquiries_deleted_by_id_users', 'website_enquiries', type_='foreignkey'
    )
    op.drop_column('website_enquiries', 'deleted_by_id')
    op.drop_column('website_enquiries', 'deleted_at')
