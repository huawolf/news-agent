"""backfill second-level precision for existing future signals"""
from typing import Sequence, Union

from alembic import op

revision: str = "0026_event_precision_backfill"
down_revision: Union[str, None] = "0025_future_event_precision"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "UPDATE signal SET event_precision = 'second' "
        "WHERE signal_type = 'future' AND event_at IS NOT NULL "
        "AND event_precision IS NULL"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE signal SET event_precision = NULL "
        "WHERE signal_type = 'future' AND event_precision = 'second'"
    )
