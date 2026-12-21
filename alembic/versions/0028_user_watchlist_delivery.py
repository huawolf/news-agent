"""Copy-once user watchlists and watchlist-only user delivery.

Revision ID: 0028_user_watchlist_delivery
Revises: 0027_future_signal_single_source
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0028_user_watchlist_delivery"
down_revision: Union[str, None] = "0027_future_signal_single_source"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("user_preference") as batch_op:
        batch_op.add_column(
            sa.Column(
                "watchlist_initialized",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )
    with op.batch_alter_table("user_delivery") as batch_op:
        batch_op.add_column(
            sa.Column(
                "watchlist_only",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("user_delivery") as batch_op:
        batch_op.drop_column("watchlist_only")
    with op.batch_alter_table("user_preference") as batch_op:
        batch_op.drop_column("watchlist_initialized")
