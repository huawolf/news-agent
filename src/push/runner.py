"""The delivery worker: one thread of work for every push target.

The worker owns the whole push path - selection, sending and bookkeeping - so
the realtime trigger and the scheduled trigger cannot drift apart. Targets are
processed one after another: a slow or broken webhook costs its own message
only, and the next target still gets its turn.

Failures are recorded in the push log rather than in a table. The durable
state that matters stays in ``signal_push`` / ``github_push``, which already
say what each target received.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Awaitable, Callable, Dict, List, Optional, Sequence

from sqlalchemy.orm import Session

from src.config import get_mode
from src.db.repositories import upsert_user_delivery
from src.push.delivery import (
    build_delivery,
    delivery_markdown,
    delivery_title,
    realtime_markdown,
    has_content,
    record_delivery,
    user_delivery_targets,
)
from src.push.digest import build_digest
from src.push.feishu import FeishuPlatform

logger = logging.getLogger(__name__)
TELEGRAM_TARGET = "telegram:public"
FEISHU_TARGET = "feishu:public"


#: The single delivery stream. Every trigger — realtime, scheduled, the
#: shared channels — puts its work here, and one worker drains the queue in
#: order. That is what keeps the pushes sequential: a slow webhook delays the
#: next message, never the collector, and two triggers never interleave.
_queue: Optional[asyncio.Queue] = None
_worker: Optional[asyncio.Task] = None
_workers = 0


async def start_delivery_worker() -> None:
    """Start the delivery stream.

    The worker is process-wide and shared, so several instances in one
    process (a test suite, say) take turns using it: it stops only once the
    last one is gone.
    """
    global _queue, _worker, _workers
    _workers += 1
    if _worker is not None:
        return
    _queue = asyncio.Queue()
    _worker = asyncio.create_task(_drain(_queue))


async def stop_delivery_worker() -> None:
    """Stop the delivery stream and wait for the current message to finish."""
    global _queue, _worker, _workers
    _workers = max(0, _workers - 1)
    if _workers:
        return
    if _worker is None:
        return
    queue, worker = _queue, _worker
    _queue, _worker = None, None
    queue.put_nowait(None)
    try:
        await worker
    except asyncio.CancelledError:  # pragma: no cover - shutdown race
        pass


def submit_delivery(job: Callable[[], Awaitable[None]]) -> bool:
    """Queue one delivery job on the shared stream.

    Returns ``False`` when no worker is running, so a caller can fall back to
    running the job inline rather than dropping a push.
    """
    if _queue is None:
        return False
    _queue.put_nowait(job)
    return True


async def _drain(queue: asyncio.Queue) -> None:
    """Run the queued delivery jobs one after another, forever."""
    while True:
        job = await queue.get()
        if job is None:
            return
        try:
            await job()
        except asyncio.CancelledError:  # pragma: no cover - shutdown race
            raise
        except Exception:  # noqa: BLE001 - one job must not stop the stream
            logger.exception("delivery job failed")


def _log_push(target_id: str, trigger: str, digest: dict, error: str = "") -> None:
    """One line per delivery attempt, in the push log."""
    counts = {
        "hot": len(digest.get("hot") or []),
        "watchlist": len(digest.get("watchlist") or []),
        "github": len(digest.get("github") or []),
    }
    summary = " ".join(f"{key}={value}" for key, value in counts.items())
    if error:
        logger.warning(
            "delivery target=%s trigger=%s %s error=%s",
            target_id,
            trigger,
            summary,
            error,
        )
        return
    logger.info("delivery target=%s trigger=%s %s", target_id, trigger, summary)


async def send_to_user_webhook(webhook_url: str, digest: dict) -> None:
    """Send one digest to a user's Feishu webhook."""
    platform = FeishuPlatform(
        {
            "enabled": True,
            "webhookUrl": webhook_url,
            "request_timeout": 30,
        }
    )
    markdown = realtime_markdown(digest) if digest.get("trigger") == "realtime" else delivery_markdown(digest)
    await platform.send(markdown, delivery_title(digest))


async def deliver_to_user(
    session: Session,
    config: dict,
    target: Dict,
    *,
    trigger: str,
    ids: Optional[Sequence[str]] = None,
    include_github: bool = True,
) -> bool:
    """Build and send one user's message, then record what they received."""
    digest = build_delivery(
        session,
        config,
        target_id=target["target_id"],
        locale=target.get("locale", ""),
        watch_assets=target["watch_assets"],
        limits=target["limits"],
        ids=ids,
        regions=target.get("regions"),
        directions=target.get("directions"),
        include_github=include_github,
        watchlist_only=bool(target.get("watchlist_only")),
    )
    digest["trigger"] = trigger
    if not has_content(digest):
        _log_push(target["target_id"], trigger, digest)
        return False
    try:
        await send_to_user_webhook(target["webhook_url"], digest)
    except Exception as exc:  # noqa: BLE001 - one target must not stop the rest
        _log_push(target["target_id"], trigger, digest, error=type(exc).__name__)
        return False
    record_delivery(session, target["target_id"], digest)
    session.commit()
    _log_push(target["target_id"], trigger, digest)
    return True


async def run_realtime_delivery(
    session: Session,
    config: dict,
    *,
    signal_ids: Optional[Sequence[str]] = None,
) -> List[str]:
    """Push the newest signals to every user who asked for realtime updates.

    ``signal_ids`` narrows the message to the signals one fetch cycle just
    added, so a realtime push is about what just happened rather than about
    everything scored in the last day.
    """
    delivered: List[str] = []
    await run_shared_realtime(session, config, signal_ids=signal_ids)
    for target in user_delivery_targets(session, config):
        if not target["realtime_enabled"]:
            continue
        ok = await deliver_to_user(
            session,
            config,
            target,
            trigger="realtime",
            ids=signal_ids,
            include_github=False,
        )
        if ok:
            delivered.append(target["user_id"])
    return delivered


async def run_shared_realtime(
    session: Session,
    config: dict,
    *,
    signal_ids: Optional[Sequence[str]] = None,
) -> None:
    """Push the new signals to the instance's own realtime-enabled channels.

    Only the channels the administrator switched on take part. Their history
    is scoped per channel, so a Telegram push does not suppress the same
    signal for the public Feishu channel.
    """
    push_config = dict(config.get("push") or {})
    for channel, target_id in (("telegram", TELEGRAM_TARGET), ("feishu", FEISHU_TARGET)):
        section = dict(push_config.get(channel) or {})
        if not section.get("enabled") or not section.get("realtimeEnabled"):
            continue
        digest = build_delivery(
            session,
            config,
            target_id=target_id,
            ids=signal_ids,
            include_github=False,
        )
        if not has_content(digest):
            continue
        try:
            from src.push import create_platform

            platform = create_platform(channel, section)
            if platform is None:
                continue
            await platform.send(realtime_markdown(digest), delivery_title(digest))
        except Exception as exc:  # noqa: BLE001 - a channel must not stop the rest
            _log_push(target_id, "realtime", digest, error=type(exc).__name__)
            continue
        record_delivery(session, target_id, digest)
        session.commit()
        _log_push(target_id, "realtime", digest)


def _schedule_due(target: Dict, now: datetime) -> bool:
    """Whether a user's schedule is due at ``now`` in the user's timezone.

    The check is deliberately simple: the weekday and the time must match, and
    the user must not have run at or after this slot already. A run at a later
    slot on the same day covers the earlier one too, so a user with a morning
    and an evening plan does not get the morning digest twice.
    """
    from zoneinfo import ZoneInfo

    try:
        zone = ZoneInfo(target["timezone"] or "UTC")
    except Exception:
        zone = ZoneInfo("UTC")
    local = now.astimezone(zone)
    names = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
    weekday = names[local.weekday()]
    stamp = local.strftime("%H:%M")
    for schedule in target["schedules"] or []:
        days = [str(day).lower() for day in (schedule.get("days") or [])]
        if days and weekday not in days:
            continue
        if str(schedule.get("time") or "") != stamp:
            continue
        last = target.get("last_scheduled_at")
        if last is not None:
            last_local = last.astimezone(zone)
            if (last_local.year, last_local.month, last_local.day) == (
                local.year,
                local.month,
                local.day,
            ) and last_local.strftime("%H:%M") >= stamp:
                continue
        return True
    return False


async def run_scheduled_delivery(session: Session, config: dict, *, now: Optional[datetime] = None) -> List[str]:
    """Push the scheduled digest to every user whose time has come."""
    moment = now or datetime.now(timezone.utc)
    delivered: List[str] = []
    for target in user_delivery_targets(session, config):
        if not target["schedule_enabled"]:
            continue
        if not _schedule_due(target, moment):
            continue
        ok = await deliver_to_user(
            session,
            config,
            target,
            trigger="scheduled",
        )
        # Record the slot even when the send fails. Signals that did not go
        # out were never marked as pushed, so the next scheduled digest
        # still carries them.
        upsert_user_delivery(
            session,
            target["user_id"],
            last_scheduled_at=moment,
        )
        session.commit()
        if ok:
            delivered.append(target["user_id"])
    return delivered


async def push_shared_channels(session: Session, config: dict, locale: str = "") -> dict:
    """Push the shared digest to the instance's own channels.

    Telegram keeps the shared, instance-wide behaviour: one watchlist, one
    limit set, one history scope. The public Feishu channel is scoped the same
    way, so neither channel hides a signal from the other.
    """
    if get_mode(config) != "master":
        from src.push.digest import push_digest

        return await push_digest(session, config, locale)

    from src.push import create_platform

    digest = {}
    for channel, section in (config.get("push") or {}).items():
        if not isinstance(section, dict):
            continue
        if not section.get("enabled") or not section.get("scheduleEnabled", True):
            continue
        target_id = f"{channel}:public"
        try:
            platform = create_platform(channel, section)
        except ValueError:
            # An unknown platform name is a config typo, not a reason to stop
            # delivering to the channels that do work.
            logger.warning("delivery target=%s unknown platform", target_id)
            continue
        if platform is None:
            continue
        channel_digest = build_digest(session, config, locale, target_id=target_id)
        if not has_content(channel_digest):
            continue
        try:
            await platform.send(delivery_markdown(channel_digest), delivery_title(channel_digest))
        except Exception as exc:
            _log_push(target_id, "scheduled", channel_digest, error=type(exc).__name__)
            continue
        record_delivery(session, target_id, channel_digest)
        session.commit()
        _log_push(target_id, "scheduled", channel_digest)
        if not digest:
            digest = channel_digest
    return digest


__all__ = [
    "deliver_to_user",
    "push_shared_channels",
    "run_realtime_delivery",
    "run_scheduled_delivery",
    "send_to_user_webhook",
]
