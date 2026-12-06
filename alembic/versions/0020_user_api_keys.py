"""User API keys

Revision ID: 0020_user_api_keys
Revises: 0019_user_delivery
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0020_user_api_keys"
down_revision: Union[str, None] = "0019_user_delivery"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "user_api_key",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("user_id", sa.String(128), nullable=False),
        sa.Column("name", sa.String(64), nullable=False, server_default=""),
        sa.Column("key_prefix", sa.String(16), nullable=False, server_default=""),
        sa.Column("key_hash", sa.String(64), nullable=False),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_user_api_key_user_id", "user_api_key", ["user_id"])
    op.create_index(
        "ix_user_api_key_key_hash", "user_api_key", ["key_hash"], unique=True
    )


def downgrade() -> None:
    op.drop_index("ix_user_api_key_key_hash", table_name="user_api_key")
    op.drop_index("ix_user_api_key_user_id", table_name="user_api_key")
    op.drop_table("user_api_key")
