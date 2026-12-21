"""Watchlist-wide Futu news batches with one asset processed per minute."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Set

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from src.adapters.futu_watchlist_news import (
    FutuNewsClient,
    FutuNewsItem,
    resolve_futu_symbol,
)
from src.config import get_futu_watchlist_news_config
from src.db.models import SYSTEM_REPORTER, Watchlist
from src.db.repositories import (
    enabled_sector_specs,
    insert_signal,
)
from src.db.session import refresh_sqlite_fts, session_scope
from src.dedup.pipeline import apply as apply_dedup
from src.dedup.pipeline import build_corpus_stats, prepare_candidate
from src.llm import SCORED_FLAG, normalize_asset_class, normalize_assets, score_batch
from src.pipeline import ORIGIN_MASTER
from src.ranking import calculate_final_score
from src.translation import queue_missing_translations

logger = logging.getLogger(__name__)

FUTU_SOURCE_NAME = "Futu"


@dataclass
class FutuAssetMemory:
    """Process-local incremental state for one watched asset."""

    last_processed_at: Optional[datetime] = None
    ids_at_last_time: Set[str] = field(default_factory=set)
    seen_ids_without_time: Set[str] = field(default_factory=set)
    last_attempt_at: Optional[datetime] = None
    last_status: str = ""
    last_error: str = ""


@dataclass
class FutuWatchlistReport:
    """Result of one minute, which processes at most one asset."""

    asset: str = ""
    futu_symbol: str = ""
    status: str = "idle"
    fetched: int = 0
    fresh: int = 0
    duplicates: int = 0
    rejected: int = 0
    inserted: int = 0
    inserted_ids: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)


class FutuWatchlistNewsRuntime:
    """In-memory batch cursor and per-asset watermarks for one service process."""

    def __init__(self, client: Optional[FutuNewsClient] = None) -> None:
        self._client = client
        self._assets: Dict[str, FutuAssetMemory] = {}
        self._batch_assets: List[str] = []
        self._batch_cursor = 0
        self._batch_started_at: Optional[datetime] = None
        self._next_batch_at: Optional[datetime] = None

    def reset(self) -> None:
        self._assets.clear()
        self._batch_assets = []
        self._batch_cursor = 0
        self._batch_started_at = None
        self._next_batch_at = None

    def snapshot(self) -> Dict:
        return {
            "assets": list(self._batch_assets),
            "cursor": self._batch_cursor,
            "started_at": self._batch_started_at.isoformat() if self._batch_started_at else None,
            "next_batch_at": self._next_batch_at.isoformat() if self._next_batch_at else None,
            "watermarks": len(self._assets),
        }

    def _client_for(self, settings: Dict) -> FutuNewsClient:
        if self._client is None:
            self._client = FutuNewsClient(
                timeout=settings["request_timeout"],
                node_binary=settings["node_binary"],
            )
        return self._client

    @staticmethod
    def _watchlist_assets(session: Session) -> List[str]:
        rows = session.scalars(
            select(Watchlist).where(
                or_(Watchlist.owner == "public", Watchlist.owner.like("user:%"))
            )
        )
        assets: Set[str] = set()
        for row in rows:
            if normalize_asset_class(row.asset_class) != "stock":
                continue
            normalized = normalize_assets(
                [row.asset], limit=1, asset_class=row.asset_class
            )
            if normalized:
                assets.add(normalized[0])
        return sorted(assets)

    def _next_asset(
        self,
        session: Session,
        settings: Dict,
        now: datetime,
    ) -> Optional[str]:
        if self._batch_cursor < len(self._batch_assets):
            asset = self._batch_assets[self._batch_cursor]
            self._batch_cursor += 1
            return asset

        if self._next_batch_at is not None and now < self._next_batch_at:
            return None

        assets = self._watchlist_assets(session)
        if not assets:
            self._batch_assets = []
            self._batch_cursor = 0
            self._batch_started_at = None
            self._next_batch_at = now + timedelta(
                minutes=settings["minimum_cycle_minutes"]
            )
            return None

        self._batch_assets = assets
        self._batch_cursor = 1
        self._batch_started_at = now
        self._next_batch_at = now + timedelta(
            minutes=max(settings["minimum_cycle_minutes"], len(assets))
        )
        return assets[0]

    @staticmethod
    def _fresh_items(
        items: List[FutuNewsItem],
        memory: FutuAssetMemory,
    ) -> List[FutuNewsItem]:
        fresh: List[FutuNewsItem] = []
        for item in items:
            if item.published_at is None:
                if item.id not in memory.seen_ids_without_time:
                    fresh.append(item)
                continue
            published = item.published_at.astimezone(timezone.utc)
            if memory.last_processed_at is None or published > memory.last_processed_at:
                fresh.append(item)
            elif published == memory.last_processed_at and item.id not in memory.ids_at_last_time:
                fresh.append(item)
        return sorted(
            fresh,
            key=lambda item: (
                item.published_at or datetime.min.replace(tzinfo=timezone.utc),
                item.id,
            ),
        )

    @staticmethod
    def _advance_memory(
        memory: FutuAssetMemory,
        items: List[FutuNewsItem],
    ) -> None:
        dated = [item for item in items if item.published_at is not None]
        if dated:
            latest = max(item.published_at for item in dated)
            assert latest is not None
            same_time = {
                item.id
                for item in dated
                if item.published_at == latest
            }
            if memory.last_processed_at is None or latest > memory.last_processed_at:
                memory.last_processed_at = latest
                memory.ids_at_last_time = same_time
            elif latest == memory.last_processed_at:
                memory.ids_at_last_time.update(same_time)
        memory.seen_ids_without_time.update(
            item.id for item in items if item.published_at is None
        )

    @staticmethod
    def _entry(item: FutuNewsItem, asset: str) -> Dict:
        return {
            "link": item.url,
            "url": item.url,
            "futu_id": item.id,
            "title": item.title,
            "summary": item.content,
            "content": item.content or item.title,
            "source": FUTU_SOURCE_NAME,
            "published": item.published_at,
            "assets": [asset],
        }

    @staticmethod
    async def _score_entries(
        entries: List[Dict],
        config: Dict,
        sectors: List[Dict],
        settings: Dict,
    ) -> tuple[List[Dict], List[str]]:
        llm_config = dict(config.get("llm") or {})
        prompts = dict(llm_config.get("prompts") or {})
        prompts["score_batch"] = settings["prompt"]
        llm_config["prompts"] = prompts
        llm_config["max_concurrent_batches"] = 1
        return await score_batch(entries, llm_config, sectors, [])

    @staticmethod
    def _signal_values(
        entry: Dict,
        prepared: Dict,
        *,
        now: datetime,
        batch_id: str,
        config: Dict,
    ) -> Dict:
        score = float(entry.get("score") or 0.0)
        assets = list(entry.get("assets") or [])
        source_urls = [prepared["canonical_url"]] if prepared["canonical_url"] else []
        return {
            "url": prepared["canonical_url"] or None,
            "url_hash": prepared["url_hash"],
            "source_urls": source_urls,
            "title": entry.get("title") or "",
            "summary": entry.get("summary") or "",
            "content": entry.get("content") or "",
            "title_search": prepared["title_search"],
            "summary_search": prepared["summary_search"],
            "keywords_search": prepared["keywords_search"],
            "content_search": prepared["content_search"],
            "keywords": list(entry.get("keywords") or []),
            "source_name": FUTU_SOURCE_NAME,
            "published_at": entry.get("published"),
            "first_seen_at": now,
            "batch_id": batch_id,
            "score": score,
            "final_score": calculate_final_score(
                score,
                assets=assets,
                first_seen_at=now,
                source_name=FUTU_SOURCE_NAME,
                text=f"{entry.get('title') or ''} {entry.get('content') or ''}",
                config=config,
            ),
            "sectors": list(entry.get("sectors") or []),
            "assets": assets,
            "direction": entry.get("direction") or "neutral",
            "region": entry.get("region"),
            "origin": ORIGIN_MASTER,
            "reported_by": SYSTEM_REPORTER,
            "is_github": False,
        }

    async def _process_asset(
        self,
        asset: str,
        config: Dict,
        settings: Dict,
        now: datetime,
        client: FutuNewsClient,
    ) -> FutuWatchlistReport:
        report = FutuWatchlistReport(asset=asset)
        memory = self._assets.setdefault(asset, FutuAssetMemory())
        memory.last_attempt_at = now
        symbol = resolve_futu_symbol(asset, settings["symbol_map"])
        if not symbol:
            report.status = "unresolved"
            changed = memory.last_status != report.status
            memory.last_status = report.status
            memory.last_error = "unable to resolve a Futu symbol"
            if changed:
                logger.warning("futu news skipped asset=%s reason=unresolved_symbol", asset)
            return report
        report.futu_symbol = symbol

        fetched = await client.fetch(symbol)
        if fetched.status != "success":
            report.status = fetched.status
            report.errors.append(fetched.error or fetched.status)
            changed = memory.last_status != fetched.status or memory.last_error != fetched.error
            memory.last_status = fetched.status
            memory.last_error = fetched.error
            if changed:
                logger.warning(
                    "futu news fetch failed asset=%s symbol=%s status=%s error=%s",
                    asset,
                    symbol,
                    fetched.status,
                    fetched.error,
                )
            return report

        memory.last_status = "success"
        memory.last_error = ""
        items = fetched.items[: settings["max_items_per_asset"]]
        report.fetched = len(items)
        fresh_items = self._fresh_items(items, memory)
        report.fresh = len(fresh_items)
        if not fresh_items:
            report.status = "no_new"
            return report

        entries = [self._entry(item, asset) for item in fresh_items]
        with session_scope() as session:
            sectors = enabled_sector_specs(session)
            if not sectors:
                raise RuntimeError("no enabled sector in the sector table")
            corpus_stats = build_corpus_stats(session, config)
            survivors: List[Dict] = []
            for entry in entries:
                prepared = prepare_candidate(entry)
                if prepared is None:
                    report.rejected += 1
                    continue
                duplicate, _ = await apply_dedup(
                    session, config, prepared, corpus_stats=corpus_stats
                )
                if duplicate:
                    report.duplicates += 1
                    continue
                survivors.append(entry)

        if not survivors:
            self._advance_memory(memory, fresh_items)
            report.status = "completed"
            if report.duplicates:
                logger.info(
                    "futu news asset=%s symbol=%s fetched=%d fresh=%d duplicates=%d inserted=0",
                    asset,
                    symbol,
                    report.fetched,
                    report.fresh,
                    report.duplicates,
                )
            return report

        scored, score_errors = await self._score_entries(
            survivors, config, sectors, settings
        )
        report.errors.extend(score_errors)
        if score_errors and not scored:
            report.status = "error"
            return report
        accepted: List[Dict] = []
        for entry in scored:
            if not entry.get(SCORED_FLAG):
                continue
            if entry.get("direction") not in {"bullish", "bearish"}:
                report.rejected += 1
                continue
            if asset not in (entry.get("assets") or []):
                report.rejected += 1
                continue
            if float(entry.get("score") or 0) < settings["minimum_score"]:
                report.rejected += 1
                continue
            if entry.get("is_aggregate") or entry.get("is_low_content") or entry.get("is_low_value"):
                report.rejected += 1
                continue
            if not all(str(entry.get(key) or "").strip() for key in ("title", "summary", "content")):
                report.rejected += 1
                continue
            accepted.append(entry)

        batch_id = f"{now.strftime('%Y%m%dT%H%M%SZ')}-futu"
        with session_scope() as session:
            for entry in accepted:
                candidate = {
                    **entry,
                    "url": entry.get("url") or entry.get("link"),
                }
                prepared = prepare_candidate(candidate)
                if prepared is None:
                    report.rejected += 1
                    continue
                duplicate, _ = await apply_dedup(session, config, prepared)
                if duplicate:
                    report.duplicates += 1
                    continue
                row = insert_signal(
                    session,
                    self._signal_values(
                        entry,
                        prepared,
                        now=now,
                        batch_id=batch_id,
                        config=config,
                    ),
                )
                session.flush()
                refresh_sqlite_fts(session, [row.url_hash])
                report.inserted += 1
                report.inserted_ids.append(row.id)
            if report.inserted_ids:
                queue_missing_translations(session, report.inserted_ids, config)

        if not score_errors:
            self._advance_memory(memory, fresh_items)
        report.status = "completed" if not score_errors else "completed_with_errors"
        logger.info(
            "futu news asset=%s symbol=%s fetched=%d fresh=%d duplicates=%d rejected=%d inserted=%d",
            asset,
            symbol,
            report.fetched,
            report.fresh,
            report.duplicates,
            report.rejected,
            report.inserted,
        )
        return report

    async def tick(
        self,
        config: Dict,
        *,
        is_master: bool,
        now: Optional[datetime] = None,
    ) -> FutuWatchlistReport:
        """Process exactly one asset from the active batch when this tick is due."""
        settings = get_futu_watchlist_news_config(config)
        if not settings["enabled"] or not is_master:
            return FutuWatchlistReport()
        moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with session_scope() as session:
            asset = self._next_asset(session, settings, moment)
            if not asset:
                return FutuWatchlistReport()
        client = self._client_for(settings)
        try:
            return await self._process_asset(asset, config, settings, moment, client)
        except Exception as exc:  # noqa: BLE001 - one asset must not kill the batch
            message = f"{type(exc).__name__}: {exc}"
            logger.exception("futu news processing failed asset=%s", asset)
            return FutuWatchlistReport(asset=asset, status="error", errors=[message])


__all__ = [
    "FutuAssetMemory",
    "FutuWatchlistNewsRuntime",
    "FutuWatchlistReport",
]
