"""api_keys.scope: allow 'reports' (read | write | reports)

Only widens the CHECK constraint; existing rows and their scopes are untouched.

Downgrade: a 'reports' key cannot exist under the old constraint. Mapping it to 'read' would
silently GIVE it more access (read can GET everything), so such keys are revoked and set to
'read' (inert because revoked); re-mint them after re-upgrading.

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-02 10:00:00

"""
from typing import Sequence, Union

from alembic import op

revision: str = '0005'
down_revision: Union[str, None] = '0004'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_constraint('ck_api_keys_scope', 'api_keys', type_='check')
    op.create_check_constraint('ck_api_keys_scope', 'api_keys', "scope IN ('read', 'write', 'reports')")


def downgrade() -> None:
    op.execute("UPDATE api_keys SET revoked_at = COALESCE(revoked_at, now()), scope = 'read' WHERE scope = 'reports'")
    op.drop_constraint('ck_api_keys_scope', 'api_keys', type_='check')
    op.create_check_constraint('ck_api_keys_scope', 'api_keys', "scope IN ('read', 'write')")
