"""Small in-process cache for immutable watchlist snapshots.

Delivery workers read the same watchlists repeatedly.  Keeping immutable
snapshots in a bounded TTL cache avoids querying the database for every user
on every realtime and scheduled push.  Writers invalidate their process-local
entry immediately; other processes observe changes after the TTL expires.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock
from time import monotonic
from typing import Hashable, Optional, Sequence

from sqlalchemy.orm import Session


WATCHLIST_CACHE_TTL_SECONDS = 300
WATCHLIST_CACHE_MAX_ENTRIES = 4096


@dataclass(frozen=True, slots=True)
class WatchlistEntry:
    """A session-independent snapshot of one watched asset."""

    asset: str
    asset_class: str
    aliases: tuple[str, ...]

    @classmethod
    def from_row(cls, row) -> "WatchlistEntry":  # noqa: ANN001 - ORM row
        return cls(
            asset=str(row.asset),
            asset_class=str(row.asset_class or "stock"),
            aliases=tuple(str(value) for value in (row.aliases or ())),
        )


_cache: "OrderedDict[Hashable, tuple[float, tuple[WatchlistEntry, ...]]]" = OrderedDict()
_cache_lock = Lock()


def _clock() -> float:
    return monotonic()


def _cache_key(session: Session, owner: str) -> tuple[int, str]:
    """Identify one database in this process plus one watchlist owner."""
    bind = session.get_bind()
    engine = getattr(bind, "engine", bind)
    return id(engine), str(owner)


def get_watchlist(session: Session, owner: str) -> Optional[tuple[WatchlistEntry, ...]]:
    """Return a cached snapshot, or ``None`` on a miss or expiry."""
    key = _cache_key(session, owner)
    now = _clock()
    with _cache_lock:
        entry = _cache.get(key)
        if entry is None:
            return None
        expires_at, rows = entry
        if now >= expires_at:
            _cache.pop(key, None)
            return None
        _cache.move_to_end(key)
        return rows


def put_watchlist(
    session: Session,
    owner: str,
    rows: Sequence[WatchlistEntry],
) -> tuple[WatchlistEntry, ...]:
    """Store and return an immutable snapshot."""
    key = _cache_key(session, owner)
    snapshot = tuple(rows)
    expires_at = _clock() + WATCHLIST_CACHE_TTL_SECONDS
    with _cache_lock:
        _cache[key] = (expires_at, snapshot)
        _cache.move_to_end(key)
        while len(_cache) > WATCHLIST_CACHE_MAX_ENTRIES:
            _cache.popitem(last=False)
    return snapshot


def invalidate_watchlist(session: Session, owner: str) -> None:
    """Drop one owner's snapshot after a write in this process."""
    key = _cache_key(session, owner)
    with _cache_lock:
        _cache.pop(key, None)


def clear_watchlist_cache() -> None:
    """Drop all snapshots, primarily when the database engine is replaced."""
    with _cache_lock:
        _cache.clear()
