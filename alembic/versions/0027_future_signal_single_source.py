"""keep one preferred source for existing future signals"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0027_future_signal_single_source"
down_revision: Union[str, None] = "0026_event_precision_backfill"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    signal = sa.table(
        "signal",
        sa.column("id", sa.String()),
        sa.column("source_urls", sa.JSON()),
        sa.column("signal_type", sa.String()),
    )
    connection = op.get_bind()
    rows = connection.execute(
        sa.select(signal.c.id, signal.c.source_urls).where(
            signal.c.signal_type == "future"
        )
    ).all()
    for signal_id, source_urls in rows:
        valid_urls = [
            str(url).strip()
            for url in (source_urls or [])
            if isinstance(url, str)
            and str(url).strip().startswith(("https://", "http://"))
        ]
        preferred = valid_urls[:1]
        if list(source_urls or []) != preferred:
            connection.execute(
                signal.update()
                .where(signal.c.id == signal_id)
                .values(source_urls=preferred)
            )


def downgrade() -> None:
    # Source selection cannot be reconstructed after the discarded URLs are removed.
    pass
