"""org chart: teams, people, photos and publications for the website's Our People page

HR's organisation chart: chart teams (not the permission teams), the people on
it with their public profile, original photo and browser-made cut-out, and each
publication the website reads, with the cut-outs it published under random keys.
New tables only; nothing existing changes.

Revision ID: ab149f82e6b1
Revises: e4b9c2d7a6f1
Create Date: 2026-11-27 16:00:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = 'ab149f82e6b1'
down_revision: str | None = 'e4b9c2d7a6f1'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _stamps() -> list[sa.Column]:
    return [
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        'org_teams',
        sa.Column('id', postgresql.UUID(as_uuid=True),
                  server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('name', sa.String(length=80), nullable=False),
        sa.Column('short_name', sa.String(length=40), nullable=False),
        sa.Column('sort_order', sa.Integer(), server_default='0', nullable=False),
        *_stamps(),
        sa.PrimaryKeyConstraint('id'),
    )

    op.create_table(
        'org_people',
        sa.Column('id', postgresql.UUID(as_uuid=True),
                  server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('user_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('name', sa.String(length=120), nullable=False),
        sa.Column('title', sa.String(length=120), server_default='', nullable=False),
        sa.Column('team_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('position', sa.String(length=10), server_default='member', nullable=False),
        sa.Column('sort_order', sa.Integer(), server_default='0', nullable=False),
        sa.Column('office', sa.String(length=2), server_default='AE', nullable=False),
        sa.Column('colour', sa.String(length=5), server_default='blue', nullable=False),
        sa.Column('bio', sa.Text(), nullable=True),
        sa.Column('skills', postgresql.JSONB(astext_type=sa.Text()),
                  server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column('linkedin_url', sa.String(length=300), nullable=True),
        sa.Column('on_website', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('consent_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('consent_by_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('photo_original', sa.LargeBinary(), nullable=True),
        sa.Column('photo_cutout', sa.LargeBinary(), nullable=True),
        sa.Column('photo_version', sa.Integer(), server_default='0', nullable=False),
        sa.Column('photo_updated_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_by_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('updated_by_id', postgresql.UUID(as_uuid=True), nullable=True),
        *_stamps(),
        sa.CheckConstraint("position IN ('md', 'head', 'member')", name='ck_org_people_position'),
        sa.CheckConstraint("office IN ('AE', 'IN')", name='ck_org_people_office'),
        sa.CheckConstraint("colour IN ('pink', 'blue')", name='ck_org_people_colour'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['team_id'], ['org_teams.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['consent_by_id'], ['users.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['created_by_id'], ['users.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['updated_by_id'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('user_id'),
    )
    op.create_index('ix_org_people_team_id', 'org_people', ['team_id'])

    op.create_table(
        'org_publications',
        sa.Column('id', postgresql.UUID(as_uuid=True),
                  server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('snapshot', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('signature', sa.String(length=64), nullable=False),
        sa.Column('published_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.Column('published_by_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.ForeignKeyConstraint(['published_by_id'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('version'),
    )

    op.create_table(
        'org_published_photos',
        sa.Column('key', sa.String(length=40), nullable=False),
        sa.Column('person_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('photo_version', sa.Integer(), nullable=False),
        sa.Column('image', sa.LargeBinary(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.ForeignKeyConstraint(['person_id'], ['org_people.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('key'),
    )
    op.create_index('ix_org_published_photos_person_id', 'org_published_photos', ['person_id'])


def downgrade() -> None:
    op.drop_index('ix_org_published_photos_person_id', table_name='org_published_photos')
    op.drop_table('org_published_photos')
    op.drop_table('org_publications')
    op.drop_index('ix_org_people_team_id', table_name='org_people')
    op.drop_table('org_people')
    op.drop_table('org_teams')
