"""Store the non-secret suffix shown in masked API keys.

Revision ID: 0021_user_api_key_suffix
Revises: 0020_user_api_keys
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0021_user_api_key_suffix"
down_revision: Union[str, None] = "0020_user_api_keys"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "user_api_key",
        sa.Column("key_suffix", sa.String(6), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column("user_api_key", "key_suffix")
