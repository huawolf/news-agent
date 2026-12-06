"""User delivery settings and per-target push history.

Revision ID: 0019_user_delivery
Revises: 0018_yield_pools
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0019_user_delivery"
down_revision: Union[str, None] = "0018_yield_pools"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: The same portable types the models use: JSONB on PostgreSQL, plain JSON on
#: SQLite. The timestamps follow the rest of the schema and are stored as
#: naive UTC, with ``UTCDateTime`` normalising them in Python.
JSONType = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "user_delivery",
        sa.Column("user_id", sa.String(128), primary_key=True),
        sa.Column("webhook_url", sa.Text(), nullable=False, server_default=""),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("realtime_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("schedule_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("schedules", JSONType, nullable=False),
        sa.Column("push_limits", JSONType, nullable=False),
        sa.Column("last_scheduled_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )

    # Recreate the history tables with composite keys on both supported
    # databases. Existing shared history belongs to both public channels.
    op.rename_table("signal_push", "signal_push_old")
    op.create_table(
        "signal_push",
        sa.Column("target_id", sa.String(160), primary_key=True),
        sa.Column("signal_id", sa.String(64), primary_key=True),
        sa.Column("url_hash", sa.String(64), nullable=False, server_default=""),
        sa.Column("title", sa.Text(), nullable=False, server_default=""),
        sa.Column("section", sa.String(16), nullable=False, server_default=""),
        sa.Column("locale", sa.String(8), nullable=False, server_default=""),
        sa.Column("pushed_at", sa.DateTime(), nullable=False),
    )
    for target in ("telegram:public", "feishu:public", "slaver:local"):
        op.execute(
            "INSERT INTO signal_push (target_id, signal_id, url_hash, title, section, locale, pushed_at) "
            f"SELECT '{target}', signal_id, url_hash, title, section, locale, pushed_at FROM signal_push_old"
        )
    op.drop_table("signal_push_old")
    op.create_index("ix_signal_push_pushed_at", "signal_push", ["pushed_at"])

    op.rename_table("github_push", "github_push_old")
    op.create_table(
        "github_push",
        sa.Column("target_id", sa.String(160), primary_key=True),
        sa.Column("url", sa.String(512), primary_key=True),
        sa.Column("full_name", sa.String(256), nullable=False, server_default=""),
        sa.Column("pushed_at", sa.DateTime(), nullable=False),
    )
    for target in ("telegram:public", "feishu:public", "slaver:local"):
        op.execute(
            "INSERT INTO github_push (target_id, url, full_name, pushed_at) "
            f"SELECT '{target}', url, full_name, pushed_at FROM github_push_old"
        )
    op.drop_table("github_push_old")


def downgrade() -> None:
    raise RuntimeError("Per-target push history cannot be safely downgraded")
