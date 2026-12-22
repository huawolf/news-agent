"""Per-target delivery: one pipeline for every push channel and every user.

Collection is shared, so a signal is scored once. Delivery is not: a Telegram
channel, the public Feishu channel and each user's own Feishu webhook have
their own watchlist, their own limits and their own memory of what was already
sent. This module holds that shared logic so a new channel or a new trigger
never needs a second copy of the selection rules.

Two triggers feed the same pipeline:

* **realtime** - right after a fetch cycle, for the signals that cycle added;
* **scheduled** - at a user's configured time, for the window since their last
  successful run.

Both build a digest with the same selection code, so a user reads the same
shape of message no matter which trigger sent it.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.api.serializers import signal_items
from src.config import (
    DEFAULT_DELIVERY_TIMEZONE,
    DEFAULT_PUSH_SCHEDULES,
    get_mode,
    get_output_language,
    get_push_limits,
)
from src.db.bootstrap import SLAVER_WATCHLIST_OWNER
from src.db.models import Signal, VISIBLE_SCORE_FLOOR
from src.db.repositories import (
    PUBLIC_TARGET,
    ensure_user_watchlist_initialized,
    get_user_delivery,
    get_user_language,
    get_user_regions,
    get_user_signal_settings,
    list_user_deliveries,
    list_watchlist,
    pushed_signal_ids,
    recent_signals,
    record_github_pushes,
    record_signal_pushes,
    upsert_user_delivery,
)
from src.push.digest import (
    DIGEST_TITLES,
    AssetLedger,
    TopicLedger,
    _github_section,
    _hot_section,
    _watchlist_section,
    digest_markdown,
)
from src.push.schedule import schedules_from_crons
from src.translation import resolve_locale

logger = logging.getLogger(__name__)


def user_target_id(user_id: str) -> str:
    """The push-history target id for one user's Feishu channel."""
    return f"feishu:user:{user_id}"


def effective_watch_assets(session: Session, user_id: Optional[str]) -> set:
    """The assets a user follows from their own watchlist.

    Personal lists are initialized as a one-time copy of the public list.
    After that, an intentionally empty list stays empty.  Anonymous/shared
    delivery callers use the public list when ``user_id`` is omitted.
    """
    if user_id:
        return {row.asset for row in list_watchlist(session, f"user:{user_id}")}
    return {row.asset for row in list_watchlist(session, "public")}


def shared_watch_assets(session: Session, config: dict, owner: Optional[str] = None) -> set:
    """The instance-wide watchlist: the portal's public list on master.

    This is used by shared channels and anonymous delivery.  Signed-in user
    targets receive their own copied list from :func:`user_delivery_targets`.
    """
    watch_owner = owner or (
        "public" if get_mode(config) == "master" else SLAVER_WATCHLIST_OWNER
    )
    return {row.asset for row in list_watchlist(session, watch_owner)}


def limits_for(row, config: dict) -> dict:
    """Merge a user's own caps over the instance defaults."""
    limits = get_push_limits(config)
    stored = dict(getattr(row, "push_limits", None) or {})
    for key in ("hot", "watchlist", "github", "max_per_topic"):
        if stored.get(key) is not None:
            limits[key] = int(stored[key])
    if stored.get("min_score") is not None:
        limits["min_score"] = float(stored["min_score"])
    return limits


def _recent_candidates(
    session: Session,
    limits: dict,
    *,
    ids: Optional[Iterable[str]] = None,
    regions: Optional[Iterable[str]] = None,
    directions: Optional[Iterable[str]] = None,
) -> List:
    """Signals eligible for a push, newest batch first then score."""
    incoming_ids = list(ids) if ids is not None else None
    region_values = list(regions or [])
    direction_values = list(directions or [])
    if ids is not None:
        # A realtime push talks about what just arrived, so the candidates
        # are looked up directly instead of through the score-ranked window.
        rows = list(
            session.scalars(
                select(Signal)
                .where(Signal.id.in_(incoming_ids))
                .where(Signal.is_github.is_(False))
                .where(Signal.score >= VISIBLE_SCORE_FLOOR)
                .where(Signal.final_score > limits["min_score"])
                .order_by(Signal.final_score.desc())
            )
        )
        if region_values:
            rows = [
                row for row in rows
                if row.region is None or row.region in region_values
            ]
        if direction_values:
            rows = [row for row in rows if row.direction in direction_values]
        return rows
    rows = recent_signals(
        session,
        hours=24,
        is_github=False,
        min_final_score=limits["min_score"],
        direction=direction_values or None,
        regions=region_values or None,
        order="score",
        limit=min(500, max(100, (limits["hot"] + limits["watchlist"]) * 10)),
    )
    return rows


def build_delivery(
    session: Session,
    config: dict,
    *,
    target_id: str,
    locale: str = "",
    watch_assets: Optional[set] = None,
    limits: Optional[dict] = None,
    ids: Optional[Iterable[str]] = None,
    regions: Optional[Iterable[str]] = None,
    directions: Optional[Iterable[str]] = None,
    include_github: bool = True,
    watchlist_only: bool = False,
    owner: Optional[str] = None,
) -> dict:
    """Build the message body for one delivery target.

    The selection rules are the digest rules: one signal per asset across the
    whole message, the hot section first, the watchlist section on what the hot
    section left free, and a topic quota. The already-pushed memory is scoped
    to ``target_id``. ``watchlist_only`` skips Hot and GitHub while retaining
    the Watchlist caps, filters and push history.
    """
    main_locale = get_output_language(config)
    content_locale = resolve_locale(locale, config)
    limits = limits or get_push_limits(config)
    already_pushed = pushed_signal_ids(session, target_id=target_id)
    candidates = _recent_candidates(
        session,
        limits,
        ids=ids,
        regions=regions,
        directions=directions,
    )
    if watch_assets is None:
        watch_assets = shared_watch_assets(session, config, owner)

    ledger = AssetLedger()
    topic_ledger = TopicLedger(limits["max_per_topic"])
    hot = []
    if not watchlist_only:
        hot = _hot_section(
            config,
            candidates,
            limits=limits,
            ledger=ledger,
            topic_ledger=topic_ledger,
            exclude_ids=already_pushed,
        )
    selected = {row.id for row in hot}

    watch = _watchlist_section(
        config,
        candidates,
        watch_assets,
        limits=limits,
        ledger=ledger,
        topic_ledger=topic_ledger,
        exclude_ids=selected | already_pushed,
    )
    selected.update(row.id for row in watch)

    github: list = []
    if include_github and not watchlist_only:
        github = _github_section(
            session,
            config,
            limits=limits,
            locale=content_locale,
            target_id=target_id,
            exclude_ids=selected,
        )

    return {
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "locale": content_locale,
        "watchlist_only": bool(watchlist_only),
        "hot": signal_items(session, hot, locale=content_locale, main_locale=main_locale),
        "watchlist": signal_items(session, watch, locale=content_locale, main_locale=main_locale),
        "github": github,
    }


def has_content(digest: dict) -> bool:
    return any(digest.get(key) for key in ("hot", "watchlist", "github"))


def record_delivery(session: Session, target_id: str, digest: dict) -> None:
    """Remember what this target received.

    Only a target's own rows are written, so a Telegram push never hides a
    signal from a user's Feishu channel.
    """
    record_github_pushes(session, digest.get("github") or [], target_id=target_id)
    record_signal_pushes(
        session,
        (digest.get("hot") or []) + (digest.get("watchlist") or []),
        target_id=target_id,
        locale=digest.get("locale", ""),
    )


def delivery_markdown(digest: dict) -> str:
    return digest_markdown(digest)


def realtime_markdown(digest: dict) -> str:
    """Render a compact realtime message with links to the source articles."""
    items = list(digest.get("hot") or []) + list(digest.get("watchlist") or [])
    locale = str(digest.get("locale") or "en")
    generated_at = str(digest.get("generated_at") or "")
    try:
        timestamp = datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
    except ValueError:
        timestamp = datetime.now(timezone.utc)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    utc_stamp = timestamp.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    direction_labels = (
        {"bullish": "利好", "bearish": "利空", "neutral": "中性"}
        if locale == "zh"
        else {"bullish": "Bullish", "bearish": "Bearish", "neutral": "Neutral"}
    )
    lines = [utc_stamp]
    for item in items:
        title = str(item.get("title") or "").replace("[", "\\[").replace("]", "\\]")
        summary = " ".join(str(item.get("summary") or "").split())
        url = str(item.get("url") or "").strip()
        assets = item.get("assets") or []
        ticker = str(assets[0]).strip() if assets else ""
        direction = direction_labels.get(str(item.get("direction") or ""), "")
        prefix = " ".join(value for value in (ticker, f"({direction})" if direction else "") if value)
        line = f"{prefix + ' ' if prefix else ''}{title}"
        if summary:
            line += f" — {summary}"
        if url:
            line += f" [原文链接]({url})"
        lines.append(line)
    return "\n".join(lines)


def delivery_title(digest: dict) -> str:
    return DIGEST_TITLES.get(str(digest.get("locale") or "en"), DIGEST_TITLES["en"])


def _schedules_from_config(config: dict) -> List[Dict]:
    """Translate the shared cron schedules into weekday + time rows."""
    delivery = dict(config.get("delivery") or {})
    stored = delivery.get("schedules")
    if stored is None:
        return [dict(item) for item in DEFAULT_PUSH_SCHEDULES]
    crons = [
        str(item.get("cron") or "")
        for item in stored
        if isinstance(item, dict)
    ] if isinstance(stored, list) else []
    return schedules_from_crons(crons)


def ensure_user_delivery(session: Session, config: dict, user_id: str):
    """Return the user's delivery row, creating it from the shared defaults.

    The defaults are a copy, not a link: the public schedule and limits are
    read once when the row is created, and the user's own edits then stand on
    their own.
    """
    row = get_user_delivery(session, user_id)
    if row is not None:
        return row

    delivery = dict(config.get("delivery") or {})
    limits = get_push_limits(config)
    schedules = _schedules_from_config(config)
    return upsert_user_delivery(
        session,
        user_id,
        webhook_url="",
        enabled=True,
        realtime_enabled=False,
        schedule_enabled=bool(schedules),
        watchlist_only=False,
        timezone_name=str(delivery.get("timezone") or DEFAULT_DELIVERY_TIMEZONE),
        schedules=schedules,
        push_limits={
            "hot": limits["hot"],
            "watchlist": limits["watchlist"],
            "github": limits["github"],
            "min_score": limits["min_score"],
            "max_per_topic": limits["max_per_topic"],
        },
    )


def user_delivery_targets(session: Session, config: dict) -> List[Dict]:
    """Every user with a usable Feishu webhook, as a delivery target.

    A target carries everything the pipeline needs: the history scope, the
    user's own limits, the assets they follow and their schedule.
    """
    targets: List[Dict] = []
    for row in list_user_deliveries(session):
        if not row.enabled or not str(row.webhook_url or "").strip():
            continue
        ensure_user_watchlist_initialized(session, row.user_id)
        limits = limits_for(row, config)
        settings = get_user_signal_settings(session, row.user_id)
        limits["min_score"] = float(settings["min_score"])
        targets.append(
            {
                "kind": "user",
                "target_id": user_target_id(row.user_id),
                "user_id": row.user_id,
                "locale": get_user_language(session, row.user_id),
                "webhook_url": str(row.webhook_url or "").strip(),
                "limits": limits,
                "regions": get_user_regions(session, row.user_id),
                "directions": settings["directions"],
                "watch_assets": effective_watch_assets(session, row.user_id),
                "realtime_enabled": bool(row.realtime_enabled),
                "schedule_enabled": bool(row.schedule_enabled),
                "watchlist_only": bool(row.watchlist_only),
                "schedules": list(row.schedules or []),
                "timezone": str(row.timezone or "UTC"),
                "last_scheduled_at": row.last_scheduled_at,
            }
        )
    return targets


__all__ = [
    "PUBLIC_TARGET",
    "build_delivery",
    "delivery_markdown",
    "delivery_title",
    "realtime_markdown",
    "effective_watch_assets",
    "ensure_user_delivery",
    "has_content",
    "limits_for",
    "record_delivery",
    "user_delivery_targets",
    "user_target_id",
]
