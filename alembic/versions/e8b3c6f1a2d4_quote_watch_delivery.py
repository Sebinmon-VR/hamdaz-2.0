"""quote watch: who gets each quote in Teams

One column on quote_watch_settings, ``delivery`` (JSONB): the chosen people
only, the person each quote is for, or both, and who the chosen people and
teams are. The row as it stands becomes "chosen people only: send_to", so
nothing changes until somebody changes it on the page. See
app/quotewatch/teams.py.

Revision ID: e8b3c6f1a2d4
Revises: d4f7a2c9e1b3
Create Date: 2026-12-22 15:00:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = 'e8b3c6f1a2d4'
down_revision: str | None = 'd4f7a2c9e1b3'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'quote_watch_settings',
        sa.Column(
            'delivery',
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.execute(
        "UPDATE quote_watch_settings SET delivery = jsonb_build_object("
        "'mode', 'chosen', 'people', jsonb_build_array(lower(send_to)), 'teams', '[]'::jsonb)"
    )


def downgrade() -> None:
    op.drop_column('quote_watch_settings', 'delivery')
