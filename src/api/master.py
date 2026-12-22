from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from typing import Annotated, Optional
from uuid import uuid4
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from sqlalchemy import select
from src.api.dependencies import admin_identity, current_identity, optional_identity
from src.api.serializers import sector_item, signal_items, source_item, translation_item, watchlist_item, yield_pool_item
from src.ai_failure_guard import AiProcessingPausedError, assert_processing_available
from src.auth import Identity
from src.config import (
    get_content_languages,
    get_failure_control_config,
    get_output_language,
    get_sync_config,
    MAX_PREFERENCE_CHARS,
)
from src.db.models import GithubCache, Sector, Signal, UserProfile
from src.db.repositories import (
    dedup_stats,
    create_user_api_key,
    create_source,
    delete_user_api_key,
    delete_yield_pools as delete_yield_pool_rows,
    delete_source,
    energy_balance,
    ensure_user_watchlist_initialized,
    get_user_profile,
    get_user_api_key,
    get_user_language,
    get_signal_by_id,
    get_user_preferences,
    github_translations_for,
    list_duplicates,
    list_energy_entries,
    list_peer_sync_states,
    list_sectors,
    list_sources,
    list_user_profiles,
    list_user_api_keys,
    list_watchlist,
    list_yield_pools as list_yield_pool_rows,
    record_peer_sync,
    rename_user_api_key,
    recent_signals,
    future_signals,
    replace_watchlist,
    set_user_regions,
    set_user_language,
    set_user_signal_settings,
    signals_between,
    public_display_name,
    translations_updated_between,
)
from src.db.session import session_scope
from src.assets import normalize_asset, normalize_assets
from src.github_display import localize_github_item
from src.runtime import default_config_path, write_config_value
from src.regions import parse_region_filter
from src.translation import resolve_locale
from src.watchlist_summary import watchlist_asset_summary


router = APIRouter()

#: The shared watchlist used by anonymous visitors and copied once to users by
#: :func:`ensure_user_watchlist_initialized` (§4.1).
WATCHLIST_OWNER = "public"
WATCHLIST_ASSET_CLASS_WHITELIST = frozenset({"stock", "crypto", "commodity"})

#: Weekday names and the time format the user settings page edits.
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
TIME_OF_DAY_PATTERN = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


def _validate_feishu_webhook(value: str) -> None:
    parsed = urlsplit(value)
    if (
        len(value) > 2048
        or any(char in value for char in "\r\n\x00")
        or parsed.scheme != "https"
        or parsed.hostname not in {"open.feishu.cn", "open.larksuite.com"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
        or not parsed.path.startswith("/open-apis/bot/v2/hook/")
    ):
        raise HTTPException(status_code=400, detail="invalid Feishu webhook")


def _delivery_payload(row) -> dict:
    """The user's delivery settings, with the webhook masked."""
    webhook = str(row.webhook_url or "")
    return {
        "webhook_url": webhook,
        "webhook_configured": bool(webhook.strip()),
        "enabled": bool(row.enabled),
        "realtime_enabled": bool(row.realtime_enabled),
        "schedule_enabled": bool(row.schedule_enabled),
        "watchlist_only": bool(row.watchlist_only),
        "timezone": str(row.timezone or "UTC"),
        "schedules": [dict(item) for item in (row.schedules or [])],
        "push_limits": dict(row.push_limits or {}),
    }


def _validate_user_schedules(schedules) -> list:
    """Normalise the weekday + time rows a user may schedule."""
    if not isinstance(schedules, list):
        raise HTTPException(status_code=400, detail="invalid schedules")
    normalized = []
    for index, item in enumerate(schedules, start=1):
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail=f"invalid schedule: {index}")
        days = item.get("days")
        if (
            not isinstance(days, list)
            or not days
            or any(not isinstance(day, str) or day.lower() not in WEEKDAYS for day in days)
            or len({day.lower() for day in days}) != len(days)
        ):
            raise HTTPException(status_code=400, detail=f"invalid schedule days: {index}")
        value = item.get("time")
        if not isinstance(value, str) or not TIME_OF_DAY_PATTERN.fullmatch(value):
            raise HTTPException(status_code=400, detail=f"invalid schedule time: {index}")
        normalized.append(
            {
                "days": [day for day in WEEKDAYS if day in {d.lower() for d in days}],
                "time": value,
            }
        )
    return normalized


def _validate_user_limits(limits) -> dict:
    """Normalise the per-section caps a user may override."""
    if not isinstance(limits, dict):
        raise HTTPException(status_code=400, detail="invalid push limits")
    cleaned = {}
    for key in ("hot", "watchlist", "github", "max_per_topic"):
        if key in limits and limits[key] is not None:
            value = limits[key]
            if not isinstance(value, int) or isinstance(value, bool) or not (0 <= value <= 100):
                raise HTTPException(status_code=400, detail=f"invalid push limit: {key}")
            cleaned[key] = value
    if limits.get("min_score") is not None:
        value = limits["min_score"]
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not (0 <= float(value) <= 100):
            raise HTTPException(status_code=400, detail="invalid push limit: min_score")
        cleaned["min_score"] = float(value)
    return cleaned


def _personal_watchlist_owner(user_id: str) -> str:
    """The owner key for one user's own watchlist."""
    return f"user:{user_id}"


def _watchlist_owner_for(session, identity: Optional[Identity]) -> str:
    """Which watchlist the caller sees.

    Signed-in users always see their own copy.  Anonymous visitors see the
    shared public list.
    """
    if identity is not None:
        return _personal_watchlist_owner(identity.user_id)
    return WATCHLIST_OWNER


@router.get("/api/server/signals")
async def public_signals(
    request: Request,
    group: str = "all",
    sector: str | None = None,
    q: str | None = None,
    direction: str | None = None,
    regions: str | None = None,
    asset: str | None = None,
    min_score: Annotated[float | None, Query(ge=0, le=100)] = None,
    locale: str | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 50,
    identity: Optional[Identity] = Depends(optional_identity),
) -> dict:
    if group not in {"all", "hot", "watchlist"}:
        raise HTTPException(status_code=400, detail="invalid group")
    # ``direction`` accepts a comma-separated list, so the portal can ask for
    # "bullish,bearish" (i.e. drop neutral) in one call.
    directions = _parse_directions(direction)
    try:
        region_filter = parse_region_filter(regions)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid region") from exc
    asset_symbol = None
    if asset:
        normalized = normalize_assets([asset], limit=1)
        if not normalized:
            raise HTTPException(status_code=400, detail="invalid asset")
        asset_symbol = normalized[0]
    config = request.app.state.config
    content_locale = resolve_locale(locale, config)
    main_locale = get_output_language(config)
    def load_page() -> dict:
        with session_scope() as session:
            watchlist_owner = _watchlist_owner_for(session, identity)
            enabled_sectors = list_sectors(session, enabled_only=True)
            allowed_names = {row.name for row in enabled_sectors}
            if sector is not None and sector not in allowed_names:
                raise HTTPException(status_code=400, detail="invalid sector")
            sector_filter = (
                sorted(allowed_names)
                if group == "hot" and sector is None
                else None
            )
            if group == "hot" and sector is None and not allowed_names:
                return {
                    "items": [],
                    "page": page,
                    "page_size": page_size,
                    "has_more": False,
                }
            rows = recent_signals(
                session,
                hours=168,
                sector=sector,
                sectors=sector_filter,
                regions=region_filter,
                direction=directions,
                min_final_score=min_score,
                asset_symbol=asset_symbol,
                owner=watchlist_owner if group == "watchlist" else None,
                watchlist_only=group == "watchlist",
                query=q,
                limit=page_size + 1,
                offset=(page - 1) * page_size,
                locale=content_locale,
                main_locale=main_locale,
                include_content=False,
            )
            if group == "watchlist" and not list_watchlist(
                session, watchlist_owner
            ):
                rows = []
            return {
                "items": signal_items(
                    session,
                    rows[:page_size],
                    locale=content_locale,
                    main_locale=main_locale,
                ),
                "page": page,
                "page_size": page_size,
                "has_more": len(rows) > page_size,
                "locale": content_locale,
                "available_locales": get_content_languages(config),
            }

    return await asyncio.to_thread(load_page)


@router.get("/api/server/future-signals")
async def public_future_signals(
    request: Request,
    locale: str | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 50,
) -> dict:
    """Anonymous financial calendar ordered by event time."""
    config = request.app.state.config
    content_locale = resolve_locale(locale, config)
    main_locale = get_output_language(config)

    def load_page() -> dict:
        with session_scope() as session:
            now = datetime.now(timezone.utc)
            rows = future_signals(
                session,
                now=now,
                limit=page_size + 1,
                offset=(page - 1) * page_size,
            )
            return {
                "items": signal_items(
                    session,
                    rows[:page_size],
                    detail=True,
                    locale=content_locale,
                    main_locale=main_locale,
                ),
                "page": page,
                "page_size": page_size,
                "has_more": len(rows) > page_size,
                "locale": content_locale,
                "available_locales": get_content_languages(config),
            }

    return await asyncio.to_thread(load_page)


@router.get("/api/server/watchlist-assets")
async def public_watchlist_assets(
    request: Request,
    sector: str | None = None,
    q: str | None = None,
    direction: str | None = None,
    regions: str | None = None,
    min_score: Annotated[float | None, Query(ge=0, le=100)] = None,
    locale: str | None = None,
    identity: Optional[Identity] = Depends(optional_identity),
) -> dict:
    """Return the Following tab's watched assets with seven-day counts.

    Counts use the same filters as the signal list and are produced by one
    aggregation query, never one query per asset.
    """
    directions = _parse_directions(direction)
    try:
        region_filter = parse_region_filter(regions)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid region") from exc
    config = request.app.state.config
    content_locale = resolve_locale(locale, config)
    main_locale = get_output_language(config)
    with session_scope() as session:
        watchlist_owner = _watchlist_owner_for(session, identity)
        allowed_names = {row.name for row in list_sectors(session, enabled_only=True)}
        if sector is not None and sector not in allowed_names:
            raise HTTPException(status_code=400, detail="invalid sector")
        return {
            "items": watchlist_asset_summary(
                session,
                watchlist_owner,
                sector=sector,
                direction=directions,
                min_final_score=min_score,
                regions=region_filter,
                query=q,
                locale=content_locale,
                main_locale=main_locale,
            )
        }


@router.get("/api/server/signals/{signal_id}")
def public_signal(request: Request, signal_id: str, locale: str | None = None) -> dict:
    config = request.app.state.config
    content_locale = resolve_locale(locale, config)
    main_locale = get_output_language(config)
    with session_scope() as session:
        row = get_signal_by_id(session, signal_id)
        if (
            row is None
            or row.score < 60
            or row.first_seen_at < datetime.now(timezone.utc) - timedelta(days=7)
        ):
            raise HTTPException(status_code=404, detail="signal not found")
        return signal_items(
            session,
            [row],
            detail=True,
            locale=content_locale,
            main_locale=main_locale,
        )[0]


@router.get("/api/server/github-trending")
def github_trending(request: Request, locale: str | None = None) -> dict:
    """Trending snapshot in the requested locale.

    New cache entries carry bilingual display text from the scoring call.
    Legacy ``github_translation`` rows remain a read fallback for pre-upgrade
    cache entries. A missing target locale keeps the main-locale text.
    """
    config = request.app.state.config
    content_locale = resolve_locale(locale, config)
    main_locale = get_output_language(config)
    with session_scope() as session:
        row = session.get(GithubCache, "latest")
        items = list(row.payload or []) if row else []
        if items and content_locale != main_locale:
            translations = github_translations_for(
                session, [item.get("url") for item in items], content_locale
            )
            items = [
                localize_github_item(
                    item,
                    content_locale,
                    main_locale,
                    legacy_translation=translations.get(item.get("url")),
                )
                for item in items
            ]
        return {
            "found": row is not None,
            "items": items,
            "fetched_at": row.fetched_at.isoformat() if row else None,
            "locale": content_locale,
        }


@router.get("/api/server/yields")
def public_yields() -> dict:
    """Current yield snapshot for the portal's wealth-management channel."""
    with session_scope() as session:
        rows = list_yield_pool_rows(session)
        return {
            "items": [yield_pool_item(row) for row in rows],
            "count": len(rows),
            "protocols": sorted({row.protocol for row in rows}),
            "chains": sorted({row.chain for row in rows}),
        }


@router.delete("/api/backoffice/yields")
def delete_yields(
    protocol: Annotated[str, Query(min_length=1, max_length=128)],
    chain: Annotated[str, Query(min_length=1, max_length=64)],
    _identity: Identity = Depends(admin_identity),
) -> dict:
    """Delete the selected protocol/chain slice from the current snapshot."""
    with session_scope() as session:
        deleted = delete_yield_pool_rows(session, protocol=protocol, chain=chain)
    return {"deleted": deleted, "protocol": protocol, "chain": chain}


@router.get("/api/server/sources")
def public_sources() -> dict:
    with session_scope() as session:
        return {"items": [source_item(row) for row in list_sources(session, "public", enabled_only=True)]}


@router.get("/api/server/sectors")
def public_sectors() -> dict:
    with session_scope() as session:
        return {"items": [sector_item(row) for row in list_sectors(session, enabled_only=True)]}


@router.get("/api/sync/signals")
async def sync_signals(
    request: Request,
    identity: Identity = Depends(current_identity),
    since: str | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    locale: str | None = None,
    translations_since: str | None = None,
    translations_page: Annotated[int, Query(ge=1)] = 1,
) -> dict:
    """Incremental shared-pool feed for one slaver.

    Two independent cursors travel together:

    - ``since`` walks newly inserted signals (``first_seen_at``);
    - ``translations_since`` walks translations that completed later
      (``signal_translation.updated_at``).

    The second one exists because a signal inserted before ``since`` can still
    gain its target-language text afterwards. Without it a slaver would keep
    showing the main-locale fallback forever. Each cursor has its own page
    number, and the slaver only advances a cursor once every page of that
    stream has been consumed.
    """
    now = datetime.now(timezone.utc)
    config = request.app.state.config
    sync_config = get_sync_config(config)
    content_locale = resolve_locale(locale, config)
    main_locale = get_output_language(config)
    floor = now - timedelta(hours=sync_config.get("max_lookback_hours", 24))
    parsed = _parse_sync_cursor(since, floor)
    translation_floor = max(
        _parse_sync_cursor(translations_since, floor, "translations_since"), floor
    )
    with session_scope() as session:
        page_size = sync_config.get("page_size", 200)
        rows = signals_between(session, parsed, now, limit=page_size + 1, offset=(page - 1) * page_size)
        translation_rows = []
        translation_has_more = False
        if content_locale != main_locale:
            translation_rows = translations_updated_between(
                session,
                translation_floor,
                now,
                content_locale,
                limit=page_size + 1,
                offset=(translations_page - 1) * page_size,
            )
            translation_has_more = len(translation_rows) > page_size
        result = {
            "items": signal_items(
                session,
                rows[:page_size],
                detail=True,
                locale=content_locale,
                main_locale=main_locale,
            ),
            "page": page,
            "page_size": page_size,
            "has_more": len(rows) > page_size,
            "since": parsed.isoformat(),
            "until": now.isoformat(),
            "locale": content_locale,
            "translations": [
                translation_item(row) for row in translation_rows[:page_size]
            ],
            "translations_page": translations_page,
            "translations_has_more": translation_has_more,
            "translations_since": translation_floor.isoformat(),
        }
    if not result["has_more"] and not result["translations_has_more"]:
        with session_scope() as state_session:
            record_peer_sync(state_session, identity.user_id, now, success=True)
    return result


def _parse_sync_cursor(
    value: str | None,
    floor: datetime,
    field: str = "since",
) -> datetime:
    """Clamp a client cursor to the allowed lookback window."""
    if not value:
        return floor
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        parsed = parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"invalid {field}") from exc
    return max(parsed, floor)


@router.get("/api/me")
async def me(identity: Identity = Depends(current_identity)) -> dict:
    with session_scope() as session:
        profile = get_user_profile(session, identity.user_id)
        return {"user_id": identity.user_id, "username": identity.username, "display_name": public_display_name(identity.user_id, profile), "membership": identity.membership, "membership_plan": identity.membership_plan, "membership_expires_at": identity.membership_expires_at, "energy_quota": identity.energy_quota, "energy_cached": identity.energy_cached, "self_code": identity.self_code, "is_admin": identity.is_admin, "energy_balance": energy_balance(session, identity.user_id)}


@router.get("/api/me/preferences")
async def get_my_preferences(identity: Identity = Depends(current_identity)) -> dict:
    with session_scope() as session:
        return get_user_preferences(session, identity.user_id)


@router.get("/api/me/delivery")
async def get_my_delivery(request: Request, identity: Identity = Depends(current_identity)) -> dict:
    """The caller's push settings.

    The row is created on first read from the shared defaults, so a new user
    starts with the instance's schedule and limits as a copy they can change.
    """
    from src.push.delivery import ensure_user_delivery

    with session_scope() as session:
        row = ensure_user_delivery(session, request.app.state.config, identity.user_id)
        return _delivery_payload(row)


@router.put("/api/me/profile")
async def put_my_profile(
    payload: dict = Body(...),
    identity: Identity = Depends(current_identity),
) -> dict:
    """Save the caller's public display name.

    The display name is the name News Agent shows for this user: on the
    portal, on a reporter profile and in a push message. It is the same
    field the reporter profile uses, so one user has one public name.
    """
    from src.api.reporters import DISPLAY_NAME_RE
    from src.db.repositories import set_user_display_name

    name = str(payload.get("display_name") or "").strip() if isinstance(payload, dict) else ""
    if not DISPLAY_NAME_RE.fullmatch(name):
        raise HTTPException(status_code=400, detail="invalid display_name")
    with session_scope() as session:
        row = set_user_display_name(session, identity.user_id, name)
        return {"user_id": identity.user_id, "display_name": row.display_name}


def _api_key_payload(row) -> dict:
    """One API key as the settings page sees it.

    The secret is not part of this shape: it exists only in the response that
    creates the key.
    """
    masked = (
        f"{row.key_prefix}...{row.key_suffix}"
        if row.key_prefix and row.key_suffix
        else row.key_prefix
    )
    return {
        "id": row.id,
        "name": row.name,
        "prefix": row.key_prefix,
        "masked_key": masked,
        "created_at": row.created_at.isoformat() if row.created_at else "",
        "created_at_utc": (
            row.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
            if row.created_at
            else ""
        ),
        "last_used_at": row.last_used_at.isoformat() if row.last_used_at else "",
    }


@router.get("/api/me/api-keys")
async def get_my_api_keys(identity: Identity = Depends(current_identity)) -> dict:
    """The caller's upload keys."""
    with session_scope() as session:
        rows = list_user_api_keys(session, identity.user_id)
        return {"items": [_api_key_payload(row) for row in rows]}


@router.post("/api/me/api-keys")
async def post_my_api_key(
    payload: dict = Body(default={}),
    identity: Identity = Depends(current_identity),
) -> dict:
    """Create an upload key for the caller.

    The secret is returned once, in this response. Only its hash is stored,
    so a lost key is replaced by a new one rather than recovered.
    """
    from src.api_keys import (
        MAX_KEYS_PER_USER,
        generate_api_key,
        valid_key_name,
    )

    name = str((payload or {}).get("name") or "").strip()
    if not valid_key_name(name):
        raise HTTPException(status_code=400, detail="invalid name")
    secret = generate_api_key()
    with session_scope() as session:
        existing = list_user_api_keys(session, identity.user_id)
        if len(existing) >= MAX_KEYS_PER_USER:
            raise HTTPException(status_code=400, detail="too many api keys")
        row = create_user_api_key(session, identity.user_id, name, secret)
        return {**_api_key_payload(row), "key": secret}


@router.patch("/api/me/api-keys/{key_id}")
async def patch_my_api_key(
    key_id: str,
    payload: dict = Body(default={}),
    identity: Identity = Depends(current_identity),
) -> dict:
    """Rename one of the caller's keys."""
    from src.api_keys import valid_key_name

    name = str((payload or {}).get("name") or "").strip()
    if not valid_key_name(name):
        raise HTTPException(status_code=400, detail="invalid name")
    with session_scope() as session:
        row = get_user_api_key(session, key_id)
        if row is None or row.user_id != identity.user_id:
            raise HTTPException(status_code=404, detail="api key not found")
        row = rename_user_api_key(session, key_id, name)
        return _api_key_payload(row)


@router.delete("/api/me/api-keys/{key_id}")
async def delete_my_api_key(
    key_id: str,
    identity: Identity = Depends(current_identity),
) -> dict:
    """Delete one of the caller's keys. The secret stops working at once."""
    with session_scope() as session:
        row = get_user_api_key(session, key_id)
        if row is None or row.user_id != identity.user_id:
            raise HTTPException(status_code=404, detail="api key not found")
        delete_user_api_key(session, key_id)
        return {"deleted": True}


@router.put("/api/me/delivery")
async def put_my_delivery(
    request: Request,
    payload: dict = Body(...),
    identity: Identity = Depends(current_identity),
) -> dict:
    """Save the caller's push settings."""
    from src.push.delivery import ensure_user_delivery

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="invalid payload")
    webhook = payload.get("webhook_url")
    if webhook is not None:
        if not isinstance(webhook, str):
            raise HTTPException(status_code=400, detail="invalid webhook")
        webhook = webhook.strip()
        if webhook:
            _validate_feishu_webhook(webhook)
    timezone_name = payload.get("timezone")
    if timezone_name is not None:
        timezone_name = str(timezone_name).strip()
        try:
            ZoneInfo(timezone_name)
        except Exception as exc:
            raise HTTPException(status_code=400, detail="invalid timezone") from exc
    schedules = payload.get("schedules")
    if schedules is not None:
        schedules = _validate_user_schedules(schedules)
    push_limits = payload.get("push_limits")
    if push_limits is not None:
        push_limits = _validate_user_limits(push_limits)

    with session_scope() as session:
        row = ensure_user_delivery(session, request.app.state.config, identity.user_id)
        if webhook is not None:
            row.webhook_url = webhook
        for key in ("enabled", "realtime_enabled", "schedule_enabled"):
            if key in payload:
                if not isinstance(payload[key], bool):
                    raise HTTPException(status_code=400, detail=f"{key} must be a boolean")
                setattr(row, key, payload[key])
        if "watchlist_only" in payload:
            if not isinstance(payload["watchlist_only"], bool):
                raise HTTPException(status_code=400, detail="watchlist_only must be a boolean")
            row.watchlist_only = payload["watchlist_only"]
        if timezone_name is not None:
            row.timezone = timezone_name
        if schedules is not None:
            row.schedules = schedules
        if push_limits is not None:
            row.push_limits = {**(row.push_limits or {}), **push_limits}
        row.updated_at = datetime.now(timezone.utc)
        return _delivery_payload(row)


@router.post("/api/me/delivery/test")
async def test_my_delivery(
    request: Request,
    payload: dict = Body(default={}),
    identity: Identity = Depends(current_identity),
) -> dict:
    """Send a test message to the caller's own webhook."""
    from src.push.delivery import ensure_user_delivery
    from src.push.feishu import FeishuPlatform

    webhook = str((payload or {}).get("webhook_url") or "").strip()
    with session_scope() as session:
        if not webhook:
            row = ensure_user_delivery(session, request.app.state.config, identity.user_id)
            webhook = str(row.webhook_url or "").strip()
    if not webhook:
        raise HTTPException(status_code=400, detail="complete the webhook URL first")
    _validate_feishu_webhook(webhook)
    with session_scope() as session:
        language = get_user_language(session, identity.user_id) or get_output_language(
            request.app.state.config
        )
    test_message = (
        "测试消息：News Agent 推送已配置成功。"
        if language == "zh"
        else "Test message: News Agent delivery is configured."
    )
    platform = FeishuPlatform({"enabled": True, "webhookUrl": webhook, "request_timeout": 15})
    try:
        await platform.send(test_message, "News Agent")
    except Exception:  # noqa: BLE001 - do not expose webhook URLs in errors
        return {"ok": False, "message": "Feishu delivery failed"}
    return {"ok": True, "message": "ok"}


@router.put("/api/me/preferences")
async def put_my_preferences(
    payload: dict = Body(...),
    identity: Identity = Depends(current_identity),
) -> dict:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="invalid payload")
    if "language" not in payload and "regions" not in payload and "signal_settings" not in payload:
        raise HTTPException(status_code=400, detail="preferences required")
    with session_scope() as session:
        try:
            if "language" in payload:
                set_user_language(session, identity.user_id, payload.get("language"))
            if "regions" in payload:
                set_user_regions(session, identity.user_id, payload.get("regions"))
            if "signal_settings" in payload:
                set_user_signal_settings(session, identity.user_id, payload.get("signal_settings"))
            preferences = get_user_preferences(session, identity.user_id)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="invalid preferences") from exc
    return preferences


@router.get("/api/me/watchlist")
async def get_my_watchlist(identity: Identity = Depends(current_identity)) -> dict:
    with session_scope() as session:
        ensure_user_watchlist_initialized(session, identity.user_id)
        owner = _personal_watchlist_owner(identity.user_id)
        return {
            "items": [watchlist_item(row) for row in list_watchlist(session, owner)],
        }


@router.put("/api/me/watchlist")
async def put_my_watchlist(payload: dict = Body(...), identity: Identity = Depends(current_identity)) -> dict:
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise HTTPException(status_code=400, detail="items must be a list")
    _validate_watchlist(items)
    with session_scope() as session:
        rows = replace_watchlist(session, _personal_watchlist_owner(identity.user_id), items)
        return {"items": [watchlist_item(row) for row in rows]}


@router.post("/api/me/watchlist")
async def add_my_watchlist(request: Request, payload: dict = Body(...), identity: Identity = Depends(current_identity)) -> dict:
    """Recognise one asset from pasted text and add it to the caller's list."""
    from src.api.console import extract_watchlist_assets
    from src.db.repositories import upsert_watchlist_asset

    text = str(payload.get("text") or "").strip()
    if not text or len(text) > 2000:
        raise HTTPException(status_code=400, detail="invalid text")
    parsed = await extract_watchlist_assets(request, text)
    with session_scope() as session:
        owner = _personal_watchlist_owner(identity.user_id)
        current = list_watchlist(session, owner)
        if len({row.asset for row in current} | {item["asset"] for item in parsed}) > 100:
            raise HTTPException(status_code=400, detail="too many watchlist items")
        for item in parsed:
            upsert_watchlist_asset(
                session, owner, item["asset"], item["asset_class"], item["aliases"]
            )
        rows = list_watchlist(session, owner)
        return {"items": [watchlist_item(row) for row in rows], "assets": [item["asset"] for item in parsed]}


@router.get("/api/backoffice/watchlist")
def get_shared_watchlist(_: Identity = Depends(admin_identity)) -> dict:
    """The shared watchlist that initializes future user copies."""
    with session_scope() as session:
        return {"items": [watchlist_item(row) for row in list_watchlist(session, WATCHLIST_OWNER)]}


@router.put("/api/backoffice/watchlist")
def put_shared_watchlist(
    payload: dict = Body(...),
    _: Identity = Depends(admin_identity),
) -> dict:
    """Replace the shared watchlist from the backoffice."""
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise HTTPException(status_code=400, detail="items must be a list")
    _validate_watchlist(items)
    with session_scope() as session:
        rows = replace_watchlist(session, WATCHLIST_OWNER, items)
        return {"items": [watchlist_item(row) for row in rows]}


@router.post("/api/backoffice/watchlist")
async def add_shared_watchlist(
    request: Request,
    payload: dict = Body(...),
    _: Identity = Depends(admin_identity),
) -> dict:
    """Recognise assets from pasted text and add them to the shared list."""
    from src.api.console import extract_watchlist_assets
    from src.db.repositories import upsert_watchlist_asset

    text = str(payload.get("text") or "").strip()
    if not text or len(text) > 2000:
        raise HTTPException(status_code=400, detail="invalid text")
    parsed = await extract_watchlist_assets(request, text)
    with session_scope() as session:
        current = list_watchlist(session, WATCHLIST_OWNER)
        if len({row.asset for row in current} | {item["asset"] for item in parsed}) > 100:
            raise HTTPException(status_code=400, detail="too many watchlist items")
        for item in parsed:
            upsert_watchlist_asset(
                session,
                WATCHLIST_OWNER,
                item["asset"],
                item["asset_class"],
                item["aliases"],
            )
        rows = list_watchlist(session, WATCHLIST_OWNER)
        return {
            "items": [watchlist_item(row) for row in rows],
            "assets": [item["asset"] for item in parsed],
        }


@router.get("/api/backoffice/users")
def users(_: Identity = Depends(admin_identity)) -> dict:
    with session_scope() as session:
        return {"items": [{"user_id": row.user_id, "username": row.username, "membership": row.membership, "is_admin": row.is_admin, "last_seen_at": row.last_seen_at.isoformat()} for row in list_user_profiles(session)]}


@router.put("/api/backoffice/users/{user_id}")
def put_user(user_id: str, payload: dict, _: Identity = Depends(admin_identity)) -> dict:
    with session_scope() as session:
        row = session.get(UserProfile, user_id)
        if row is None:
            raise HTTPException(status_code=404, detail="user not found")
        if "is_admin" in payload:
            row.is_admin = bool(payload["is_admin"])
        return {"user_id": row.user_id, "is_admin": row.is_admin}


@router.get("/api/backoffice/sectors")
def sectors(_: Identity = Depends(admin_identity)) -> dict:
    with session_scope() as session:
        return {"items": [sector_item(row) for row in list_sectors(session)]}


@router.put("/api/backoffice/sectors")
def put_sectors(payload: dict, _: Identity = Depends(admin_identity)) -> dict:
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise HTTPException(status_code=400, detail="items must be a list")
    if len(items) > 100:
        raise HTTPException(status_code=400, detail="too many sectors")
    with session_scope() as session:
        for item in items:
            if not isinstance(item, dict) or not str(item.get("name") or "").strip() or len(str(item.get("name") or "").strip()) > 64:
                raise HTTPException(status_code=400, detail="invalid sector")
            if not isinstance(item.get("keywords", []), list) or any(not isinstance(value, str) for value in item.get("keywords", [])):
                raise HTTPException(status_code=400, detail="invalid sector keywords")
            try:
                sort_weight = int(item.get("sort_weight", 0))
                sort_order = int(item.get("sort_order", 0))
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail="invalid sector ordering") from exc
            row = session.get(Sector, item.get("id")) if item.get("id") else None
            if row is None:
                row = session.scalar(select(Sector).where(Sector.name == item["name"]))
            if row is None:
                row = Sector(id=uuid4().hex, name=str(item["name"]).strip())
                session.add(row)
            row.name = str(item["name"]).strip()
            row.keywords = list(item.get("keywords") or [])
            row.sort_weight = sort_weight
            row.sort_order = sort_order
            row.enabled = bool(item.get("enabled", row.enabled))
        return {"items": [sector_item(row) for row in list_sectors(session)]}


@router.post("/api/backoffice/sectors/reclassify")
async def reclassify(request: Request, _: Identity = Depends(admin_identity), hours: Annotated[int, Query(ge=1, le=720)] = 24) -> dict:
    from src.llm import DIRECTIONS, normalize_assets, score_batch
    from src.regions import normalize_signal_region
    from src.db.repositories import enabled_sector_specs

    try:
        assert_processing_available("sector_reclassification")
    except AiProcessingPausedError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    with session_scope() as session:
        rows = list(session.scalars(select(Signal).where(Signal.first_seen_at >= cutoff).order_by(Signal.first_seen_at.asc())))
        if not rows:
            return {"accepted": True, "hours": hours, "reclassified": 0}
        known_sectors = enabled_sector_specs(session)
        allowed = {spec["name"] for spec in known_sectors}
        try:
            scored, errors = await score_batch(
                [{"link": row.url or "", "title": row.title, "content": row.content, "summary": row.summary, "source": row.source_name} for row in rows],
                request.app.state.config.get("llm") or {},
                known_sectors,
                failure_policy=get_failure_control_config(request.app.state.config),
            )
        except AiProcessingPausedError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        for row, item in zip(rows, scored, strict=True):
            row.score = float(item.get("score") or row.score)
            # Reclassification writes straight to the row, so it has to repeat the
            # §5.1 normalisation the scoring path already applies; otherwise a
            # hallucinated sector name or a Chinese asset lands in the pool.
            row.sectors = [name for name in (item.get("sectors") or []) if name in allowed]
            row.assets = normalize_assets(item.get("assets")) or normalize_assets(row.assets)
            row.direction = item.get("direction") if item.get("direction") in DIRECTIONS else "neutral"
            row.region = normalize_signal_region(item.get("region"), row.sectors)
        return {"accepted": True, "hours": hours, "reclassified": len(rows), "errors": errors}


@router.get("/api/backoffice/dedup-duplicates")
def duplicates(_: Identity = Depends(admin_identity), hours: Annotated[int, Query(ge=1, le=720)] = 168, match_level: str | None = None, signal_id: str | None = None, page: Annotated[int, Query(ge=1)] = 1) -> dict:
    with session_scope() as session:
        rows = list_duplicates(session, hours=hours, match_level=match_level, signal_id=signal_id, limit=100, offset=(page - 1) * 100)
        return {"items": [{"id": row.id, "candidate_url": row.candidate_url, "candidate_title": row.candidate_title, "matched_signal_id": row.matched_signal_id, "match_level": row.match_level, "decided_by": row.decided_by, "bm25_score": row.bm25_score, "confidence": row.confidence, "reason": row.reason, "created_at": row.created_at.isoformat()} for row in rows], "page": page}


@router.get("/api/backoffice/dedup-duplicates/stats")
def duplicate_stats(_: Identity = Depends(admin_identity), hours: Annotated[int, Query(ge=1, le=720)] = 168) -> dict:
    with session_scope() as session:
        return dedup_stats(session, hours)


@router.get("/api/backoffice/energy")
def energy(_: Identity = Depends(admin_identity), user_id: str | None = None) -> dict:
    with session_scope() as session:
        return {"balance": energy_balance(session, user_id) if user_id else None, "items": [{"user_id": row.user_id, "event_type": row.event_type, "signal_id": row.signal_id, "delta": row.delta, "balance_after": row.balance_after, "created_at": row.created_at.isoformat()} for row in list_energy_entries(session, user_id=user_id)]}


@router.get("/api/backoffice/models")
def models(request: Request, _: Identity = Depends(admin_identity)) -> dict:
    config = request.app.state.config
    llm = config.get("llm") or {}
    dedup = config.get("dedup") or {}
    return {
        "llm": {"model": llm.get("model", ""), "base_url": llm.get("base_url", ""), "api_key_configured": bool(llm.get("api_key_name"))},
        "dedup": {"method": "url_bm25", "bm25_high_threshold": dedup.get("bm25_high_threshold", 20.0)},
    }


@router.get("/api/backoffice/preferences")
def backoffice_preferences(request: Request, _: Identity = Depends(admin_identity)) -> dict:
    return {"preferences": str(request.app.state.config.get("personal_preferences") or "")}


@router.put("/api/backoffice/preferences")
def put_backoffice_preferences(request: Request, payload: dict = Body(...), _: Identity = Depends(admin_identity)) -> dict:
    """Save the instance's natural-language ranking preference.

    The text feeds the scoring prompt's ``{preferences}`` slot, so it is persisted
    to ``config.json`` and mirrored into the in-memory ``llm`` section.
    """
    text = str(payload.get("preferences") or "").strip()
    if len(text) > MAX_PREFERENCE_CHARS:
        raise HTTPException(status_code=400, detail="preferences too long")
    write_config_value("personal_preferences", text, default_config_path())
    config = request.app.state.config
    config["personal_preferences"] = text
    config.setdefault("llm", {})["personal_preferences"] = text
    return {"preferences": text}


@router.get("/api/backoffice/sync-state")
def sync_state(_: Identity = Depends(admin_identity)) -> dict:
    with session_scope() as session:
        return {"items": [{"user_id": row.user_id, "last_pulled_at": row.last_pulled_at.isoformat() if row.last_pulled_at else None, "last_success_at": row.last_success_at.isoformat() if row.last_success_at else None, "last_failure_at": row.last_failure_at.isoformat() if row.last_failure_at else None} for row in list_peer_sync_states(session)]}


@router.get("/api/backoffice/sources")
def backoffice_sources(_: Identity = Depends(admin_identity)) -> dict:
    with session_scope() as session:
        return {"items": [source_item(row) for row in list_sources(session, "public")]}


@router.put("/api/backoffice/sources/{kind}/{key}")
def put_backoffice_source(kind: str, key: str, payload: dict = Body(...), _: Identity = Depends(admin_identity)) -> dict:
    if kind == "feed":
        raise HTTPException(status_code=400, detail="Feed sources are managed by the seed catalog")
    with session_scope() as session:
        rows = list_sources(session, "public", kinds=[kind])
        row = next((item for item in rows if item.key == key), None)
        if row is None:
            row = create_source(session, "public", kind, key)
        for field in ("title", "xml_url", "enabled"):
            if field in payload:
                setattr(row, field, payload[field])
        if isinstance(payload.get("params"), dict):
            row.params = payload["params"]
        session.flush()
        return source_item(row)


@router.delete("/api/backoffice/sources/{kind}/{key}")
def remove_backoffice_source(kind: str, key: str, _: Identity = Depends(admin_identity)) -> dict:
    if kind == "feed":
        raise HTTPException(status_code=400, detail="Feed sources are managed by the seed catalog")
    with session_scope() as session:
        return {"deleted": delete_source(session, "public", kind, key)}


def _parse_directions(value: str | None) -> list[str] | None:
    """Parse the comma-separated ``direction`` filter, rejecting unknown values."""
    if not value:
        return None
    directions = [item.strip() for item in value.split(",") if item.strip()]
    if not directions or any(item not in {"bullish", "bearish", "neutral"} for item in directions):
        raise HTTPException(status_code=400, detail="invalid direction")
    return directions


def _validate_watchlist(items: list) -> None:
    if len(items) > 100:
        raise HTTPException(status_code=400, detail="too many watchlist items")
    allowed_classes = WATCHLIST_ASSET_CLASS_WHITELIST
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="invalid watchlist item")
        asset_class = str(item.get("asset_class") or "stock")
        asset = normalize_asset(item.get("asset"), asset_class=asset_class)
        if not asset:
            raise HTTPException(status_code=400, detail="invalid asset")
        if asset_class not in allowed_classes or asset in seen:
            raise HTTPException(status_code=400, detail="invalid watchlist item")
        seen.add(asset)
