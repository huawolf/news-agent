"""Canonicalise stored asset identifiers as MARKET:SYMBOL."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from src.assets import normalize_asset


revision: str = "0029_market_qualified_assets"
down_revision: Union[str, None] = "0028_user_watchlist_delivery"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

JSONType = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _normalized_aliases(values, asset: str) -> list[str]:
    result = []
    seen = set()
    for value in values or []:
        if not isinstance(value, str):
            continue
        clean = value.strip()
        key = clean.casefold()
        if not clean or not key or key == asset.casefold() or key in seen:
            continue
        seen.add(key)
        result.append(clean)
        if len(result) >= 10:
            break
    return result


def upgrade() -> None:
    connection = op.get_bind()
    signal = sa.table(
        "signal",
        sa.column("id", sa.String()),
        sa.column("assets", JSONType),
        sa.column("sectors", JSONType),
    )
    for signal_id, raw_assets, sectors in connection.execute(
        sa.select(signal.c.id, signal.c.assets, signal.c.sectors)
    ):
        if not isinstance(raw_assets, list):
            continue
        normalized = []
        for raw in raw_assets:
            value = normalize_asset(raw, sectors=sectors or ())
            if value and value not in normalized:
                normalized.append(value)
        if normalized != raw_assets:
            connection.execute(
                signal.update()
                .where(signal.c.id == signal_id)
                .values(assets=normalized)
            )

    report_queue = sa.table(
        "report_queue",
        sa.column("id", sa.String()),
        sa.column("payload", JSONType),
    )
    for queue_id, payload in connection.execute(
        sa.select(report_queue.c.id, report_queue.c.payload)
    ):
        if not isinstance(payload, dict) or not isinstance(payload.get("assets"), list):
            continue
        normalized = []
        for raw in payload["assets"]:
            value = normalize_asset(
                raw, sectors=payload.get("sectors") or ()
            )
            if value and value not in normalized:
                normalized.append(value)
        if normalized != payload["assets"]:
            updated = dict(payload)
            updated["assets"] = normalized
            connection.execute(
                report_queue.update()
                .where(report_queue.c.id == queue_id)
                .values(payload=updated)
            )

    watchlist = sa.table(
        "watchlist",
        sa.column("id", sa.String()),
        sa.column("owner", sa.String()),
        sa.column("asset", sa.String()),
        sa.column("asset_class", sa.String()),
        sa.column("aliases", JSONType),
        sa.column("created_at", sa.DateTime()),
    )
    rows = connection.execute(
        sa.select(watchlist).order_by(
            watchlist.c.owner, watchlist.c.created_at, watchlist.c.id
        )
    ).mappings()
    grouped: dict[str, dict[str, dict]] = {}
    changed_owners: set[str] = set()
    for row in rows:
        canonical = (
            normalize_asset(row["asset"], asset_class=row["asset_class"])
            or row["asset"]
        )
        owner_groups = grouped.setdefault(row["owner"], {})
        if canonical in owner_groups:
            target = owner_groups[canonical]
            target["aliases"] = _normalized_aliases(
                [*(target["aliases"] or []), *(row["aliases"] or [])],
                canonical,
            )
            changed_owners.add(row["owner"])
            continue
        if canonical != row["asset"]:
            changed_owners.add(row["owner"])
        owner_groups[canonical] = {
            "id": row["id"],
            "owner": row["owner"],
            "asset": canonical,
            "asset_class": row["asset_class"],
            "aliases": _normalized_aliases(row["aliases"], canonical),
            "created_at": row["created_at"],
        }

    for owner in changed_owners:
        connection.execute(watchlist.delete().where(watchlist.c.owner == owner))
        connection.execute(watchlist.insert(), list(grouped[owner].values()))


def downgrade() -> None:
    # The original marketless spelling cannot be reconstructed reliably.
    pass
