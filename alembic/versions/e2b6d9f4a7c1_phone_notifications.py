"""phone notifications: phones, messages, who got them, and the switches

Four new tables, and two switches on the holiday calendar's entries ("send to
phones", and a reminder the day before), both off on every entry there is.
Nothing goes to any phone because of this migration.

Joins the two lines it needs: c7f2a9d5e3b8 (live) and a3e7c5b9d214 (the holiday
calendar for selected teams and people), which this is built on.

Revision ID: e2b6d9f4a7c1
Revises: c7f2a9d5e3b8, a3e7c5b9d214
Create Date: 2026-12-31 12:00:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = 'e2b6d9f4a7c1'
down_revision: str | Sequence[str] | None = ('c7f2a9d5e3b8', 'a3e7c5b9d214')
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = postgresql.UUID(as_uuid=True)
JSONB = postgresql.JSONB(astext_type=sa.Text())


def _id() -> sa.Column:
    return sa.Column('id', UUID, server_default=sa.text('gen_random_uuid()'), nullable=False)


def _times() -> list[sa.Column]:
    return [sa.Column(name, sa.DateTime(timezone=True), server_default=sa.text('now()'),
                      nullable=False) for name in ('created_at', 'updated_at')]


def _list(name: str) -> sa.Column:
    return sa.Column(name, JSONB, server_default=sa.text("'[]'::jsonb"), nullable=False)


def _to(name: str, table: str, *, gone: str = 'CASCADE') -> sa.Column:
    return sa.Column(name, UUID, sa.ForeignKey(f'{table}.id', ondelete=gone), nullable=True)


def upgrade() -> None:
    op.create_table(
        'push_phones', _id(), *_times(),
        _to('user_id', 'users'), _to('person_id', 'attendance_people'),
        sa.Column('link_version', sa.Integer()),
        sa.Column('device', sa.String(64), nullable=False),
        sa.Column('channel', sa.String(8), nullable=False),
        sa.Column('address', sa.Text(), nullable=False),
        sa.Column('keys', JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column('name', sa.String(60)),
        sa.Column('gone_at', sa.DateTime(timezone=True)),
        sa.PrimaryKeyConstraint('id'),
        sa.CheckConstraint('user_id IS NOT NULL OR person_id IS NOT NULL',
                           name='ck_push_phone_whose'),
        sa.CheckConstraint("channel IN ('expo', 'web')", name='ck_push_phone_channel'),
    )
    op.create_index('ix_push_phones_user_id', 'push_phones', ['user_id'])
    op.create_index('ix_push_phones_person_id', 'push_phones', ['person_id'])
    op.create_index('uq_push_phone_device', 'push_phones', ['device'], unique=True)
    op.create_index('uq_push_phone_address', 'push_phones', ['address'], unique=True)

    op.create_table(
        'push_messages', _id(), *_times(),
        sa.Column('title', sa.String(80), nullable=False),
        sa.Column('body', sa.String(400), nullable=False),
        sa.Column('link', sa.String(300)),
        sa.Column('office', sa.String(10), nullable=False),
        _list('team_ids'), _list('user_ids'), _list('person_ids'),
        sa.Column('send_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('state', sa.String(10), nullable=False),
        sa.Column('sent_at', sa.DateTime(timezone=True)),
        sa.Column('trouble', sa.String(300)),
        sa.Column('source', sa.String(120)),
        _to('created_by_id', 'users', gone='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.CheckConstraint("office IN ('all', 'AE', 'IN', 'selected')",
                           name='ck_push_message_office'),
    )
    op.create_index('uq_push_message_source', 'push_messages', ['source'], unique=True,
                    postgresql_where=sa.text('source IS NOT NULL'))
    op.create_index('ix_push_messages_due', 'push_messages', ['state', 'send_at'])

    op.create_table(
        'push_sends', _id(), *_times(),
        _to('message_id', 'push_messages'), _to('notification_id', 'notifications'),
        _to('user_id', 'users'), _to('person_id', 'attendance_people'),
        _to('phone_id', 'push_phones', gone='SET NULL'),
        sa.Column('state', sa.String(10), nullable=False),
        sa.Column('ticket', sa.String(80)),
        sa.Column('error', sa.String(300)),
        sa.Column('opened_at', sa.DateTime(timezone=True)),
        sa.PrimaryKeyConstraint('id'),
        sa.CheckConstraint('(message_id IS NULL) <> (notification_id IS NULL)',
                           name='ck_push_send_of_one'),
    )
    op.create_index('uq_push_send_message_phone', 'push_sends', ['message_id', 'phone_id'],
                    unique=True, postgresql_where=sa.text(
                        'message_id IS NOT NULL AND phone_id IS NOT NULL'))
    op.create_index('uq_push_send_alert_phone', 'push_sends', ['notification_id', 'phone_id'],
                    unique=True, postgresql_where=sa.text(
                        'notification_id IS NOT NULL AND phone_id IS NOT NULL'))
    op.create_index('ix_push_sends_message', 'push_sends', ['message_id'])
    op.create_index('ix_push_sends_receipts', 'push_sends', ['created_at'],
                    postgresql_where=sa.text("state = 'sent' AND ticket IS NOT NULL"))

    op.create_table(
        'push_rules', *_times(),
        sa.Column('key', sa.String(32), nullable=False),
        sa.Column('is_on', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('office', sa.String(10), server_default=sa.text("'all'"), nullable=False),
        _list('team_ids'), _list('user_ids'),
        sa.Column('since', sa.DateTime(timezone=True)),
        _to('updated_by_id', 'users', gone='SET NULL'),
        sa.PrimaryKeyConstraint('key'),
    )

    for name in ('push', 'push_before'):
        op.add_column('hr_calendar_entries', sa.Column(
            name, sa.Boolean(), server_default=sa.text('false'), nullable=False))


def downgrade() -> None:
    for name in ('push_before', 'push'):
        op.drop_column('hr_calendar_entries', name)
    for table in ('push_rules', 'push_sends', 'push_messages', 'push_phones'):
        op.drop_table(table)
