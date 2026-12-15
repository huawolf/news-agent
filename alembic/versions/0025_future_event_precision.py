"""record whether a future event carries a date or second-level time"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0025_future_event_precision"
down_revision: Union[str, None] = "0024_future_signals"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "signal",
        sa.Column("event_precision", sa.String(16), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("signal", "event_precision")
