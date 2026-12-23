"""supplier library: suppliers, their offers and each priced item

Three new tables, nothing existing changed: ``suppliers``, ``supplier_offers``
(one quote each, from a costing or a mail, unique by its source so a repeat
run adds nothing twice) and ``supplier_prices`` (its items). See
app/suppliers/library.py.

Revision ID: f6c1a9e4d7b2
Revises: e8b3c6f1a2d4
Create Date: 2026-12-23 12:00:00.000000
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = 'f6c1a9e4d7b2'
down_revision: str | None = 'e8b3c6f1a2d4'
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


def _json(name: str, empty: str) -> sa.Column:
    return sa.Column(name, postgresql.JSONB(astext_type=sa.Text()),
                     server_default=sa.text(f"'{empty}'::jsonb"), nullable=False)


def upgrade() -> None:
    op.create_table(
        'suppliers',
        sa.Column('name', sa.String(200), nullable=False),
        sa.Column('name_key', sa.String(200), nullable=False),
        sa.Column('aliases', postgresql.ARRAY(sa.Text()), server_default=sa.text("'{}'::text[]"),
                  nullable=False),
        sa.Column('domains', postgresql.ARRAY(sa.String(200)),
                  server_default=sa.text("'{}'::varchar[]"), nullable=False),
        _json('details', '{}'), _json('sources', '{}'), _json('flags', '[]'),
        sa.Column('is_supplier', sa.Boolean(), server_default=sa.text('true'), nullable=False),
        sa.Column('note', sa.Text()),
        sa.Column('updated_by_id', postgresql.UUID(as_uuid=True),
                  sa.ForeignKey('users.id', ondelete='SET NULL')),
        *_base(),
    )
    op.create_index('ix_suppliers_name_key', 'suppliers', ['name_key'])
    op.create_index('ix_suppliers_domains', 'suppliers', ['domains'], postgresql_using='gin')
    op.create_table(
        'supplier_offers',
        sa.Column('supplier_id', postgresql.UUID(as_uuid=True),
                  sa.ForeignKey('suppliers.id', ondelete='CASCADE'), nullable=False),
        sa.Column('source', sa.String(20), nullable=False),
        sa.Column('source_key', sa.String(520), nullable=False),
        sa.Column('supplier_quote_id', postgresql.UUID(as_uuid=True),
                  sa.ForeignKey('supplier_quotes.id', ondelete='SET NULL')),
        sa.Column('quote_request_id', postgresql.UUID(as_uuid=True),
                  sa.ForeignKey('quote_requests.id', ondelete='SET NULL')),
        sa.Column('reference', sa.String(300)),
        sa.Column('mailbox', sa.String(320)),
        sa.Column('sender_email', sa.String(320)),
        sa.Column('sender_name', sa.String(200)),
        sa.Column('subject', sa.Text()),
        sa.Column('web_link', sa.Text()),
        sa.Column('files', postgresql.ARRAY(sa.Text()), server_default=sa.text("'{}'::text[]"),
                  nullable=False),
        sa.Column('offered_at', sa.DateTime(timezone=True)),
        sa.Column('quote_number', sa.String(100)),
        sa.Column('currency', sa.String(3)),
        sa.Column('total', sa.Numeric(18, 2)),
        sa.Column('validity', sa.Text()),
        sa.Column('delivery_time', sa.Text()),
        sa.Column('payment_terms', sa.Text()),
        sa.Column('chosen', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('state', sa.String(20), nullable=False),
        _json('problems', '[]'),
        sa.Column('checked_by_id', postgresql.UUID(as_uuid=True),
                  sa.ForeignKey('users.id', ondelete='SET NULL')),
        sa.Column('checked_at', sa.DateTime(timezone=True)),
        *_base(),
        sa.UniqueConstraint('source_key', name='uq_supplier_offers_source'),
    )
    op.create_index('ix_supplier_offers_supplier', 'supplier_offers', ['supplier_id'])
    op.create_index('ix_supplier_offers_state', 'supplier_offers', ['state'])
    op.create_table(
        'supplier_prices',
        sa.Column('offer_id', postgresql.UUID(as_uuid=True),
                  sa.ForeignKey('supplier_offers.id', ondelete='CASCADE'), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('description', sa.Text(), nullable=False),
        sa.Column('part_number', sa.String(120)),
        sa.Column('part_key', sa.String(120)),
        sa.Column('brand', sa.String(120)),
        sa.Column('unit', sa.String(40)),
        sa.Column('quantity', sa.Numeric(18, 4)),
        sa.Column('unit_price', sa.Numeric(18, 4)),
        sa.Column('line_total', sa.Numeric(18, 2)),
        *_base(),
    )
    op.create_index('ix_supplier_prices_offer', 'supplier_prices', ['offer_id'])
    op.create_index('ix_supplier_prices_part', 'supplier_prices', ['part_key'])


def downgrade() -> None:
    op.drop_table('supplier_prices')
    op.drop_table('supplier_offers')
    op.drop_table('suppliers')
