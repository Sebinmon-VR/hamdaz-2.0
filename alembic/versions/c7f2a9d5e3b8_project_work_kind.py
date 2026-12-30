"""projects: built, improved or fixed

One new column, nothing existing changed: ``project_tasks.kind``, which column
of the projects report a finished task stands in (app/projects/report.py). Every
task already there reads "built".

Revision ID: c7f2a9d5e3b8
Revises: b5e9a3d7c2f4
Create Date: 2026-12-29 12:00:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = 'c7f2a9d5e3b8'
down_revision: str | None = 'b5e9a3d7c2f4'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('project_tasks', sa.Column(
        'kind', sa.String(length=10), server_default=sa.text("'built'"), nullable=False))


def downgrade() -> None:
    op.drop_column('project_tasks', 'kind')
