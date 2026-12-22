"""Digest assembly (§5.3).

A digest has three sections — hot signals, watchlist signals and GitHub
repos. The selection rules live here, in one place, because every rule below
exists to stop the reader from seeing the same thing twice:

1. **Asset dedup across the whole digest.** An asset appears at most once in
   the entire digest: the highest-scoring signal for that asset wins, and
   the asset is spent for good. A digest that pushes five Bitcoin stories is
   five stories about one event, which is exactly the noise the reader opened
   the channel to avoid. The hot section spends first, so the watchlist
   section can only use assets the hot section left free.
2. **Already-pushed suppression.** A signal that was pushed before never goes
   out again. The pool keeps it visible for days, so without this memory the
   morning and evening digests would repeat the same rows.
3. **Cross-section exclusion.** The watchlist section never repeats a signal
   the hot section already carried. This is a consequence of rule 1: the two
   sections share one asset ledger, so a spent asset cannot reappear.

The three rules are applied in that order, so a signal is dropped by the
earliest rule that catches it and the reason is unambiguous.
"""
from __future__ import annotations

import logging
from typing import Any, Iterable, Optional, Sequence

from src.api.serializers import signal_items
from src.config import get_output_language
from src.db.repositories import (
    PUBLIC_TARGET,
    get_github_cache,
    pushed_github_urls,
    recent_signals,
    record_github_pushes,
    record_signal_pushes,
)
from src.github_display import localize_github_item
from . import send_to_platforms

logger = logging.getLogger(__name__)


def _github_item(repo: dict, *, locale: str = "", main_locale: str = "en") -> dict:
    """Map a ``github_cache`` payload entry to the digest item shape.

    The renderer reads title / url / summary. The scorer's summary (main
    locale) is preferred over the raw one-liner description, and the star
    count lives in ``stars_total``.
    """
    localized = localize_github_item(repo, locale, main_locale)
    full_name = str(localized.get("full_name") or "").strip()
    display_name = str(localized.get("name") or "").strip()
    return {
        "title": display_name or full_name or str(localized.get("url") or ""),
        "url": localized.get("url"),
        "summary": str(
            localized.get("summary") or localized.get("description") or ""
        ).strip(),
        "stars": localized.get("stars") or localized.get("stars_total"),
    }


class AssetLedger:
    """Which assets a digest has already spent (§5.3 rule 1).

    One ledger is shared by the hot and the watchlist section, so an asset
    appears at most once in the whole digest: the hot section spends ``BTC``,
    and the watchlist section cannot spend it again. Without a shared ledger
    the reader would meet the same Bitcoin story under two headings.

    Rows arrive in the pool's own order — newest batch first, then
    ``final_score`` descending — so the first row seen for an asset is the
    best one. A signal without assets is a signal about no particular asset
    and is always kept: there is nothing to collide with.
    """

    def __init__(self) -> None:
        self.taken_assets: set[str] = set()
        self.taken_ids: set[str] = set()

    def take(self, row: Any, *, exclude_ids: Iterable[str] = ()) -> bool:
        """Claim ``row`` for the digest. ``False`` means it is a duplicate."""
        if row.id in exclude_ids or row.id in self.taken_ids:
            return False
        assets = [str(asset) for asset in (row.assets or [])]
        if assets:
            if any(asset in self.taken_assets for asset in assets):
                # Any overlap means the reader would see the same asset twice.
                # A multi-asset signal is rejected as a whole; it must not
                # slip through merely because one of its other assets is new.
                return False
            self.taken_assets.update(assets)
        self.taken_ids.add(row.id)
        return True

    def select(
        self,
        rows: Sequence[Any],
        *,
        limit: int,
        exclude_ids: Iterable[str] = (),
        topic_ledger: "TopicLedger | None" = None,
    ) -> list:
        """Claim the best rows for ``limit`` slots, one per asset."""
        excluded = set(exclude_ids)
        selected: list = []
        for row in rows:
            if topic_ledger is not None and not topic_ledger.can_take(row):
                continue
            if self.take(row, exclude_ids=excluded):
                if topic_ledger is not None:
                    topic_ledger.take(row)
                selected.append(row)
            if len(selected) >= limit:
                break
        return selected


class TopicLedger:
    """Keep one topic from crowding out the rest of the digest."""

    def __init__(self, max_per_topic: int = 0) -> None:
        self.max_per_topic = max(0, int(max_per_topic or 0))
        self.counts: dict[str, int] = {}

    @staticmethod
    def topic_key(row: Any) -> str:
        sectors = [str(value) for value in (row.sectors or []) if value]
        if sectors:
            return sectors[0]
        return str(row.source_name or "unknown")

    def can_take(self, row: Any) -> bool:
        topic = self.topic_key(row)
        return not (
            self.max_per_topic and self.counts.get(topic, 0) >= self.max_per_topic
        )

    def take(self, row: Any) -> None:
        topic = self.topic_key(row)
        self.counts[topic] = self.counts.get(topic, 0) + 1


def _hot_section(
    config: dict,
    candidates: Sequence[Any],
    *,
    limits: dict,
    ledger: AssetLedger,
    topic_ledger: TopicLedger,
    exclude_ids: set[str],
) -> list:
    """The highest-scoring signals of the last 24 hours (§5.3 rule 1)."""
    if limits["hot"] <= 0:
        return []
    return ledger.select(
        candidates,
        limit=limits["hot"],
        exclude_ids=exclude_ids,
        topic_ledger=topic_ledger,
    )


def _watchlist_section(
    config: dict,
    candidates: Sequence[Any],
    watch_assets: set[str],
    *,
    limits: dict,
    ledger: AssetLedger,
    topic_ledger: TopicLedger,
    exclude_ids: set[str],
) -> list:
    """Watchlist signals, one per asset, on assets the hot section left free.

    The candidate window is wider than the limit because the asset dedup drops
    rows: a 10-signal limit may need to look past the first ten rows to fill
    ten distinct assets. The asset ledger is shared with the hot section, so
    an asset the hot section already spent cannot reappear here.
    """
    if limits["watchlist"] <= 0:
        return []
    if not watch_assets:
        return []
    matching = [
        row for row in candidates if watch_assets.intersection(set(row.assets or []))
    ]
    return ledger.select(
        matching,
        limit=limits["watchlist"],
        exclude_ids=exclude_ids,
        topic_ledger=topic_ledger,
    )


def _github_section(
    session,
    config: dict,
    *,
    limits: dict,
    locale: str = "",
    target_id: str = PUBLIC_TARGET,
    exclude_ids: set[str],
) -> list:
    """GitHub repos from the trending cache, minus what was pushed before.

    GitHub Trending lives outside the signal pool (§5.4), so it has its own
    push history and its own window. When the cache is empty the section
    falls back to legacy GitHub signal rows.
    """
    if limits["github"] <= 0:
        return []
    pushed = pushed_github_urls(
        session, target_id=target_id, window_days=limits["github_window_days"]
    )
    cache = get_github_cache(session)
    if cache:
        # New cache entries carry the scorer's bilingual fields; legacy entries
        # fall back to the main-locale display text. Map the selected variant to
        # the shape the markdown renderer expects.
        candidates = sorted(
            (
                repo
                for repo in (cache.payload or [])
                if repo.get("url") not in pushed
            ),
            key=lambda repo: repo.get("first_seen_at") or "",
            reverse=True,
        )
        main_locale = get_output_language(config)
        return [
            _github_item(repo, locale=locale, main_locale=main_locale)
            for repo in candidates
        ][: limits["github"]]
    rows = [
        item
        for item in recent_signals(session, hours=24, is_github=True, limit=100)
        if item.id not in exclude_ids and item.url not in pushed
    ][: limits["github"]]
    return signal_items(session, rows)


def build_digest(
    session,
    config: dict,
    locale: str = "",
    *,
    target_id: str = PUBLIC_TARGET,
    watch_assets: Optional[set] = None,
    limits: Optional[dict] = None,
    owner: Optional[str] = None,
    ids: Optional[Iterable[str]] = None,
    include_github: bool = True,
) -> dict:
    """Compile the push payload in one locale.

    Only title / summary / keywords switch language; ``content`` is never part
    of a digest, so nothing here needs the source-language body.

    ``target_id`` scopes the already-pushed memory, so two channels never
    suppress each other. ``watch_assets`` and ``limits`` let one user's
    digest use that user's own watchlist and caps.

    The selection rules live in :mod:`src.push.delivery`, which every push
    target shares; this function is the shared-channel entry point into it.
    """
    from src.push.delivery import build_delivery

    return build_delivery(
        session,
        config,
        target_id=target_id,
        locale=locale,
        watch_assets=watch_assets,
        limits=limits,
        ids=ids,
        include_github=include_github,
        owner=owner,
    )


DIGEST_SECTIONS = {
    "en": ("# Investment Signals", "Hot Signals", "Watchlist Signals", "GitHub Trending"),
    "zh": ("# 投资信号", "热点资讯", "关注资讯", "GitHub 趋势"),
}

#: Platform notification subject, which is visible before the body is opened.
DIGEST_TITLES = {
    "en": "Investment Signals",
    "zh": "投资信号",
}


def digest_markdown(digest: dict) -> str:
    title, hot_label, watch_label, github_label = DIGEST_SECTIONS.get(
        str(digest.get("locale") or "en"), DIGEST_SECTIONS["en"]
    )
    lines = [title, ""]
    sections = (
        ((watch_label, "watchlist"),)
        if digest.get("watchlist_only")
        else (
            (hot_label, "hot"),
            (watch_label, "watchlist"),
            (github_label, "github"),
        )
    )
    for heading, key in sections:
        lines.extend([f"## {heading}", ""])
        for item in digest.get(key) or []:
            lines.append(f"- [{item.get('title', '')}]({item.get('url', '')}) — {item.get('summary', '')}")
        lines.append("")
    return "\n".join(lines).strip()


async def push_digest(session, config: dict, locale: str = "") -> dict:
    digest = build_digest(session, config, locale)
    await send_to_platforms(
        digest_markdown(digest),
        config.get("push") or {},
        title=DIGEST_TITLES.get(str(digest["locale"]), DIGEST_TITLES["en"]),
    )
    # Written only after the digest was sent: the push history records what
    # was actually pushed, never merely pooled (§5.3 rule 2).
    record_github_pushes(session, digest.get("github") or [], target_id=PUBLIC_TARGET)
    record_signal_pushes(
        session,
        (digest.get("hot") or []) + (digest.get("watchlist") or []),
        target_id=PUBLIC_TARGET,
        locale=digest["locale"],
    )
    return digest
