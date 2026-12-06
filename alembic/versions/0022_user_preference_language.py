"""Store each user's selected output language.

Revision ID: 0022_user_preference_language
Revises: 0021_user_api_key_suffix
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0022_user_preference_language"
down_revision: Union[str, None] = "0021_user_api_key_suffix"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "user_preference",
        sa.Column("language", sa.String(8), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column("user_preference", "language")
