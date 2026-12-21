"""Daily local future-signal mining through the xAI Responses API."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from sqlalchemy.orm import Session

from src.assets import normalize_asset
from src.config import (
    PROJECT_ROOT,
    get_content_languages,
    get_future_signals_config,
    get_output_language,
    resolve_env_value,
)
from src.db.models import SYSTEM_REPORTER
from src.db.repositories import (
    future_signals_for_asset,
    insert_signal,
    queue_translation,
)
from src.db.session import refresh_sqlite_fts
from src.dedup.pipeline import apply as apply_dedup
from src.dedup.pipeline import build_corpus_stats, prepare_candidate
from src.dedup.tokenizer import normalize_keywords
from src.pipeline import ORIGIN_MASTER, slaver_origin
from src.regions import normalize_signal_region

logger = logging.getLogger(__name__)

FUTURE_SIGNAL_TYPE = "future"
FUTURE_SOURCE_NAME = "Grok"
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SECOND_TIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$"
)


@dataclass
class FutureSignalReport:
    assets_total: int = 0
    assets_succeeded: int = 0
    inserted: int = 0
    duplicates: int = 0
    errors: List[str] = field(default_factory=list)
    inserted_ids: List[str] = field(default_factory=list)


def _prompt_path(config: Dict) -> Path:
    path = Path(get_future_signals_config(config)["prompt"])
    return path if path.is_absolute() else PROJECT_ROOT / path


def _render_prompt(
    config: Dict,
    *,
    asset_area: str,
    asset: str,
    now: datetime,
    existing: Sequence[Dict],
) -> str:
    settings = get_future_signals_config(config)
    template = _prompt_path(config).read_text(encoding="utf-8")
    replacements = {
        "{asset_area}": asset_area,
        "{sectors}": ", ".join(
            next(
                (
                    item["sectors"]
                    for item in settings["assets"]
                    if item["asset"] == asset
                ),
                [],
            )
        ),
        "{asset}": asset,
        "{current_time}": now.isoformat().replace("+00:00", "Z"),
        "{lookahead_days}": str(settings["lookahead_days"]),
        "{output_language_instruction}": (
            "Write every natural-language field in Chinese. "
            if get_output_language(config) == "zh"
            else "Write every natural-language field in English. "
        ),
        "{existing_future_signals_json}": json.dumps(
            list(existing), ensure_ascii=False, indent=2
        ),
    }
    for placeholder, value in replacements.items():
        template = template.replace(placeholder, value)
    return template


def _output_schema() -> Dict:
    string = {"type": "string"}
    array = {"type": "array", "items": string}
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["items"],
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "event_at",
                        "title_zh",
                        "title_en",
                        "summary_zh",
                        "summary_en",
                        "content_zh",
                        "content_en",
                        "direction",
                        "keywords_zh",
                        "keywords_en",
                        "sources",
                    ],
                    "properties": {
                        "event_at": {"type": "string"},
                        "title_zh": string,
                        "title_en": string,
                        "summary_zh": string,
                        "summary_en": string,
                        "content_zh": string,
                        "content_en": string,
                        "direction": {"type": "string", "enum": ["bullish", "bearish"]},
                        "keywords_zh": array,
                        "keywords_en": array,
                        "sources": array,
                    },
                },
            },
        },
    }


def _response_text(data: Dict) -> str:
    value = data.get("output_text")
    if isinstance(value, str) and value.strip():
        return value
    parts: List[str] = []
    for item in data.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for part in item.get("content") or []:
            if isinstance(part, dict) and part.get("type") == "output_text":
                parts.append(str(part.get("text") or ""))
    return "".join(parts)


def _json_payload(text_value: str) -> Dict:
    text_value = (text_value or "").strip()
    try:
        value = json.loads(text_value)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text_value, re.DOTALL)
        if not match:
            raise ValueError("future-signal response contains no JSON object") from None
        value = json.loads(match.group())
    if not isinstance(value, dict) or not isinstance(value.get("items"), list):
        raise ValueError("future-signal response has no items array")
    return value


async def _call_grok(
    prompt: str,
    *,
    config: Dict,
) -> Dict:
    import aiohttp

    settings = get_future_signals_config(config)
    api_key = resolve_env_value(config, settings["api_key_name"])
    if not api_key:
        raise ValueError(f"environment variable {settings['api_key_name']} is required")
    url = f"{settings['base_url'].rstrip('/')}/responses"
    payload = {
        "model": settings["model"],
        "input": [{"role": "user", "content": prompt}],
        "tools": [{"type": "web_search"}],
        "text": {
            "format": {
                "type": "json_schema",
                "name": "future_signals",
                "schema": _output_schema(),
                "strict": True,
            }
        },
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    timeout = aiohttp.ClientTimeout(total=settings["request_timeout"])
    error: Optional[Exception] = None
    for attempt in range(settings["max_retries"] + 1):
        try:
            async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
                async with session.post(url, headers=headers, json=payload) as response:
                    if response.status in {429, 500, 502, 503, 504} and attempt < settings["max_retries"]:
                        await asyncio.sleep(2**attempt)
                        continue
                    body = await response.text()
                    if response.status != 200:
                        raise RuntimeError(
                            f"xAI API error {response.status}: {body[:500]}"
                        )
                    return _json_payload(_response_text(await response.json()))
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
            error = exc
            if attempt < settings["max_retries"]:
                await asyncio.sleep(2**attempt)
                continue
            break
    raise RuntimeError(str(error or "xAI request failed"))


def _event_at(value: object) -> tuple[Optional[datetime], str]:
    text_value = str(value or "").strip()
    if not text_value:
        return None, ""
    if _DATE_ONLY_RE.fullmatch(text_value):
        try:
            parsed_date = datetime.fromisoformat(text_value)
        except ValueError:
            return None, ""
        # A date-only event stays eligible through that UTC calendar day.
        return parsed_date.replace(
            hour=23, minute=59, second=59, tzinfo=timezone.utc
        ), "date"
    if not _SECOND_TIME_RE.fullmatch(text_value):
        return None, ""
    try:
        parsed = datetime.fromisoformat(text_value.replace("Z", "+00:00"))
    except ValueError:
        return None, ""
    if parsed.tzinfo is None:
        return None, ""
    return parsed.astimezone(timezone.utc).replace(microsecond=0), "second"


def _future_url(asset: str, event_at: datetime, title: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    digest = hashlib.sha256(
        f"{asset}|{event_at.isoformat()}|{normalized}".encode("utf-8")
    ).hexdigest()
    return f"https://future.news-agent.local/{asset.lower()}/{digest}"


def _source_urls(value: object) -> List[str]:
    if not isinstance(value, list):
        return []
    return list(
        dict.fromkeys(
            str(item).strip()
            for item in value
            if isinstance(item, str) and str(item).strip().startswith(("https://", "http://"))
        )
    )[:1]


def _normalized_item(
    item: object,
    *,
    now: datetime,
    lookahead_days: int,
) -> Optional[Dict]:
    if not isinstance(item, dict):
        return None
    event_at, event_precision = _event_at(item.get("event_at"))
    if event_at is None:
        return None
    if event_precision == "date":
        if not (now.date() <= event_at.date() <= (now + timedelta(days=lookahead_days)).date()):
            return None
    elif event_at <= now or event_at > now + timedelta(days=lookahead_days):
        return None
    direction = str(item.get("direction") or "")
    if direction not in {"bullish", "bearish"}:
        return None
    title_zh = str(item.get("title_zh") or "").strip()
    title_en = str(item.get("title_en") or "").strip()
    summary_zh = str(item.get("summary_zh") or "").strip()
    summary_en = str(item.get("summary_en") or "").strip()
    content_zh = str(item.get("content_zh") or "").strip()
    content_en = str(item.get("content_en") or "").strip()
    sources = _source_urls(item.get("sources"))
    if not all((title_zh, title_en, summary_zh, summary_en, content_zh, content_en)):
        return None
    keywords_zh = normalize_keywords(item.get("keywords_zh"), limit=10) or [
        value for value in re.split(r"\s+", title_zh) if value
    ][:10]
    keywords_en = normalize_keywords(item.get("keywords_en"), limit=10) or [
        value for value in re.split(r"\s+", title_en.lower()) if value
    ][:10]
    return {
        "event_at": event_at,
        "event_precision": event_precision,
        "title_zh": title_zh,
        "title_en": title_en,
        "summary_zh": summary_zh,
        "summary_en": summary_en,
        "content_zh": content_zh,
        "content_en": content_en,
        "direction": direction,
        "keywords_zh": keywords_zh,
        "keywords_en": keywords_en,
        "sources": sources,
    }


def _values(
    item: Dict,
    prepared: Dict,
    *,
    asset_area: str,
    sectors: Sequence[str],
    asset: str,
    main_locale: str,
    origin: str,
    now: datetime,
    batch_id: str,
) -> Dict:
    canonical_asset = normalize_asset(asset, sectors=sectors) or asset
    selected = "zh" if main_locale == "zh" else "en"
    return {
        "url": prepared["canonical_url"],
        "url_hash": prepared["url_hash"],
        "source_urls": list(item["sources"]),
        "title": item[f"title_{selected}"],
        "summary": item[f"summary_{selected}"],
        "content": item[f"content_{selected}"],
        "title_search": prepared["title_search"],
        "summary_search": prepared["summary_search"],
        "keywords_search": prepared["keywords_search"],
        "content_search": prepared["content_search"],
        "keywords": list(item[f"keywords_{selected}"]),
        "source_name": FUTURE_SOURCE_NAME,
        "published_at": now,
        "first_seen_at": now,
        "batch_id": batch_id,
        "score": 100.0,
        "final_score": 100.0,
        "sectors": list(sectors),
        "assets": [canonical_asset],
        "direction": item["direction"],
        "region": normalize_signal_region(asset_area, sectors),
        "signal_type": FUTURE_SIGNAL_TYPE,
        "asset_area": asset_area,
        "event_at": item["event_at"],
        "event_precision": item["event_precision"],
        "origin": origin,
        "reported_by": SYSTEM_REPORTER,
        "is_github": False,
    }


async def run_future_signal_cycle(
    session: Session,
    config: Dict,
    *,
    owner: str,
    is_master: bool,
    now: Optional[datetime] = None,
) -> FutureSignalReport:
    """Mine and persist future signals without translation or LLM scoring."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    settings = get_future_signals_config(config)
    report = FutureSignalReport(assets_total=len(settings["assets"]))
    if not settings["enabled"] or not settings["assets"]:
        return report

    from src.db.repositories import list_sectors

    enabled_sectors = {row.name for row in list_sectors(session, enabled_only=True)}
    existing_by_asset = {
        item["asset"]: future_signals_for_asset(
            session,
            item["asset"],
            now,
            main_locale=get_output_language(config),
        )
        for item in settings["assets"]
    }
    # Release the read transaction before waiting on external API calls.
    session.commit()
    semaphore = asyncio.Semaphore(settings["max_concurrent_requests"])

    async def discover(item: Dict) -> tuple[Dict, Optional[Dict], str]:
        async with semaphore:
            try:
                result = await _call_grok(
                    _render_prompt(
                        config,
                        asset_area=item["asset_area"],
                        asset=item["asset"],
                        now=now,
                        existing=existing_by_asset[item["asset"]],
                    ),
                    config=config,
                )
                return item, result, ""
            except Exception as exc:  # noqa: BLE001 - one asset must not stop the rest
                return item, None, str(exc)

    responses = await asyncio.gather(*(discover(item) for item in settings["assets"]))
    main_locale = get_output_language(config)
    other_locale = next(
        (locale for locale in get_content_languages(config) if locale != main_locale),
        "",
    )
    batch_id = f"{now.strftime('%Y%m%dT%H%M%SZ')}-future"
    corpus_stats = build_corpus_stats(session, config)
    origin = ORIGIN_MASTER if is_master else slaver_origin(owner)

    for item_meta, result, error in responses:
        if result is None:
            report.errors.append(f"{item_meta['asset']}: {error}")
            continue
        report.assets_succeeded += 1
        asset_sectors = [
            value for value in item_meta["sectors"] if value in enabled_sectors
        ]
        if not asset_sectors:
            report.errors.append(
                f"{item_meta['asset']}: no enabled sector matches {item_meta['sectors']}"
            )
            continue
        inserted_for_asset = 0
        for raw in result.get("items") or []:
            item = _normalized_item(
                raw,
                now=now,
                lookahead_days=settings["lookahead_days"],
            )
            if item is None:
                continue
            selected = "zh" if main_locale == "zh" else "en"
            candidate = {
                "url": _future_url(item_meta["asset"], item["event_at"], item[f"title_{selected}"]),
                "title": item[f"title_{selected}"],
                "summary": item[f"summary_{selected}"],
                "content": item[f"content_{selected}"],
                "assets": [item_meta["asset"]],
                "keywords": item[f"keywords_{selected}"],
                "sectors": asset_sectors,
                "direction": item["direction"],
                "source": FUTURE_SOURCE_NAME,
                "published": now,
            }
            prepared = prepare_candidate(candidate)
            if prepared is None:
                continue
            duplicate, _ = await apply_dedup(
                session, config, prepared, corpus_stats=corpus_stats
            )
            if duplicate:
                report.duplicates += 1
                continue
            row = insert_signal(
                session,
                _values(
                    item,
                    prepared,
                    asset_area=item_meta["asset_area"],
                    sectors=asset_sectors,
                    asset=item_meta["asset"],
                    main_locale=main_locale,
                    origin=origin,
                    now=now,
                    batch_id=batch_id,
                ),
            )
            session.flush()
            if other_locale:
                queue_translation(
                    session,
                    row.id,
                    other_locale,
                    title=item[f"title_{other_locale}"],
                    summary=item[f"summary_{other_locale}"],
                    content=item[f"content_{other_locale}"],
                    keywords=item[f"keywords_{other_locale}"],
                    status="completed",
                )
            refresh_sqlite_fts(session, [row.url_hash])
            report.inserted += 1
            report.inserted_ids.append(row.id)
            inserted_for_asset += 1
            if inserted_for_asset >= settings["max_events_per_asset"]:
                break
    return report


__all__ = ["FutureSignalReport", "run_future_signal_cycle"]
