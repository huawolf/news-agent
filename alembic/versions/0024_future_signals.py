"""store locally mined future signals in the signal tables"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0024_future_signals"
down_revision: Union[str, None] = "0023_report_queue"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "signal",
        sa.Column("signal_type", sa.String(16), nullable=False, server_default="news"),
    )
    op.add_column("signal", sa.Column("asset_area", sa.String(64), nullable=True))
    op.add_column("signal", sa.Column("event_at", sa.DateTime(), nullable=True))
    op.create_index(
        "ix_signal_type_event_at", "signal", ["signal_type", "event_at"]
    )

    op.add_column(
        "signal_translation",
        sa.Column("content", sa.Text(), nullable=False, server_default=""),
    )
    op.add_column(
        "signal_translation",
        sa.Column("content_search", sa.Text(), nullable=False, server_default=""),
    )

    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table("signal") as batch_op:
            batch_op.alter_column("signal_type", server_default=None)
        with op.batch_alter_table("signal_translation") as batch_op:
            batch_op.alter_column("content", server_default=None)
            batch_op.alter_column("content_search", server_default=None)
    else:
        op.alter_column("signal", "signal_type", server_default=None)
        op.alter_column("signal_translation", "content", server_default=None)
        op.alter_column("signal_translation", "content_search", server_default=None)


def downgrade() -> None:
    op.drop_column("signal_translation", "content_search")
    op.drop_column("signal_translation", "content")
    op.drop_index("ix_signal_type_event_at", table_name="signal")
    op.drop_column("signal", "event_at")
    op.drop_column("signal", "asset_area")
    op.drop_column("signal", "signal_type")
