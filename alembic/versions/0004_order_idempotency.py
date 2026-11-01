"""orders.external_ref + request_fingerprint (idempotent order creation)

Adds the idempotency key and the request fingerprint to `orders`, a CHECK that they are both
NULL or both set, and a PARTIAL UNIQUE index on (shop_id, external_ref) WHERE external_ref IS NOT NULL.
No backfill: existing orders keep NULL/NULL.

Lock note: ADD COLUMN (nullable, no default) is metadata-only; ADD CONSTRAINT CHECK and the
non-concurrent CREATE INDEX scan `orders` once and block writes to it meanwhile. Fine at pilot
size. For a large table use `ADD CONSTRAINT ... NOT VALID` + `VALIDATE CONSTRAINT` and
`CREATE UNIQUE INDEX CONCURRENTLY` (inside `autocommit_block()`). Not measured on a big table.

Downgrade is lossy by nature: it drops every stored key and fingerprint (replays stop working).

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-01 10:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = '0004'
down_revision: Union[str, None] = '0003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('orders', sa.Column('external_ref', sa.String(length=128), nullable=True))
    op.add_column('orders', sa.Column('request_fingerprint', sa.String(length=80), nullable=True))
    op.create_check_constraint(
        'ck_order_ref_fingerprint', 'orders', '(external_ref IS NULL) = (request_fingerprint IS NULL)'
    )
    op.create_index(
        'uq_order_shop_external_ref',
        'orders',
        ['shop_id', 'external_ref'],
        unique=True,
        postgresql_where=sa.text('external_ref IS NOT NULL'),
    )


def downgrade() -> None:
    op.drop_index('uq_order_shop_external_ref', table_name='orders')
    op.drop_constraint('ck_order_ref_fingerprint', 'orders', type_='check')
    op.drop_column('orders', 'request_fingerprint')
    op.drop_column('orders', 'external_ref')
