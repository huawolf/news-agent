"""Persist MCP report items for an independent processing worker.

Revision ID: 0023_report_queue
Revises: 0022_user_preference_language
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0023_report_queue"
down_revision: Union[str, None] = "0022_user_preference_language"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

JSONType = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "report_queue",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("user_id", sa.String(128), nullable=False),
        sa.Column("queue_batch_id", sa.String(64), nullable=False),
        sa.Column("source_url", sa.Text(), nullable=False, server_default=""),
        sa.Column("payload", JSONType, nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("available_at", sa.DateTime(), nullable=False),
        sa.Column("locked_at", sa.DateTime(), nullable=True),
        sa.Column("lease_until", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=False, server_default=""),
        sa.Column("result", JSONType, nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_report_queue_claim",
        "report_queue",
        ["status", "available_at"],
        unique=False,
    )
    op.create_index(
        "ix_report_queue_user_created",
        "report_queue",
        ["user_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_report_queue_batch",
        "report_queue",
        ["queue_batch_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_report_queue_batch", table_name="report_queue")
    op.drop_index("ix_report_queue_user_created", table_name="report_queue")
    op.drop_index("ix_report_queue_claim", table_name="report_queue")
    op.drop_table("report_queue")
