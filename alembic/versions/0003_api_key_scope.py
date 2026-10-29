"""api_keys.scope (read | write)

Existing keys get 'write' (server_default) so their behaviour does not change.

Revision ID: 0003
Revises: 0002
Create Date: 2026-10-29 10:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = '0003'
down_revision: Union[str, None] = '0002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('api_keys', sa.Column('scope', sa.String(length=10), server_default='write', nullable=False))
    op.create_check_constraint('ck_api_keys_scope', 'api_keys', "scope IN ('read', 'write')")


def downgrade() -> None:
    op.drop_constraint('ck_api_keys_scope', 'api_keys', type_='check')
    op.drop_column('api_keys', 'scope')
