"""website enquiry settings: the people told when an enquiry comes in

One row, set on the website enquiries page: the people picked there get every
new enquiry by email and in Teams, both from IT Support. Empty until somebody
picks; until then nothing changes.

Revision ID: c6e1a8d3f2b7
Revises: b9d4e2f7a1c3
Create Date: 2026-12-01 16:00:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = 'c6e1a8d3f2b7'
down_revision: str | None = 'b9d4e2f7a1c3'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.create_table(
        'website_enquiry_settings',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('recipient_ids', postgresql.ARRAY(UUID),
                  server_default=sa.text("'{}'::uuid[]"), nullable=False),
        sa.Column('by_email', sa.Boolean(), server_default=sa.text('true'), nullable=False),
        sa.Column('by_teams', sa.Boolean(), server_default=sa.text('true'), nullable=False),
        sa.Column('updated_by_id', UUID, nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True),
                  server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True),
                  server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['updated_by_id'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )


def downgrade() -> None:
    op.drop_table('website_enquiry_settings')
