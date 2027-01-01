"""Price-move-triggered Futu + Grok event discovery.

One Binance combined-stream WebSocket supplies best bid/ask prices for every
watched contract. An asset is analyzed only after its rolling one-hour move
crosses the configured threshold. Trigger history lives in process memory and
intentionally resets on restart.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Deque, Dict, List, Optional, Tuple
from sqlalchemy.orm import Session

from src.adapters.futu_watchlist_news import (
    FutuNewsClient,
    FutuNewsItem,
    resolve_futu_symbol,
)
from src.assets import normalize_asset
from src.config import (
    PROJECT_ROOT,
    get_output_language,
    get_price_move_events_config,
)
from src.db.models import SYSTEM_REPORTER
from src.db.repositories import insert_signal
from src.db.session import refresh_sqlite_fts
from src.dedup.pipeline import apply as apply_dedup
from src.dedup.pipeline import build_corpus_stats, prepare_candidate
from src.llm import _build_batch_prompt, _merge_scores, _parse_score_response
from src.pipeline import ORIGIN_MASTER
from src.ranking import calculate_final_score
from src.translation import store_scored_translations
from src.xai_responses import call_xai_responses

logger = logging.getLogger(__name__)

PRICE_EVENT_SOURCE_NAME = "Grok"
TRIGGER_LINK = "market-move-trigger"
READY_GRACE_SECONDS = 300.0
MAX_STREAMS_PER_CONNECTION = 1024

# Binance does not label leveraged or inverse ETFs in exchangeInfo, so keep the
# current USDⓈ-M universe here and prevent these products from entering the
# price-move stream. Update this set when Binance lists another such fund.
LEVERAGED_OR_INVERSE_ETF_ASSETS = frozenset(
    {
        "US:AMDL",
        "US:ANDD",
        "US:ANUU",
        "US:DAMD",
        "US:INTW",
        "US:KORU",
        "US:MSTU",
        "US:MUU",
        "US:MVLL",
        "US:NVD",
        "US:NVDL",
        "US:RAM",
        "US:SKDD",
        "US:SKUU",
        "US:SNXX",
        "US:SOXL",
        "US:SOXS",
        "US:SQQQ",
        "US:STXX",
        "US:TBT",
        "US:TMF",
        "US:TQQQ",
        "US:TSLL",
        "US:TZA",
        "US:UVXY",
    }
)


def _combined_stream_url(base_url: str, streams: List[str]) -> str:
    """Build one Binance combined-stream URL for a complete symbol set."""
    base = base_url.rstrip("/")
    if base.endswith("/ws"):
        base = base[:-3]
    elif base.endswith("/stream"):
        base = base[:-7]
    return f"{base}/stream?streams={'/'.join(streams)}"


@dataclass(frozen=True, slots=True)
class BinanceContract:
    """One Binance perpetual contract tracked by the all-market stream."""

    asset: str
    symbol: str
    kind: str


@dataclass(frozen=True, slots=True)
class PriceMoveTrigger:
    """An immutable snapshot captured when one asset crosses a trigger gate."""

    contract: BinanceContract
    current_price: float
    reference_price: float
    change_pct: float
    observed_at: datetime
    reason: str

    @property
    def expected_direction(self) -> str:
        return "bullish" if self.change_pct > 0 else "bearish"


@dataclass(slots=True)
class AssetPriceState:
    """In-memory rolling prices and trigger cooldown for one contract."""

    samples: Deque[Tuple[float, float]] = field(default_factory=deque)
    last_trigger_at: Optional[float] = None
    last_trigger_price: Optional[float] = None
    in_flight: bool = False


@dataclass(slots=True)
class PriceEventResult:
    """Result of analyzing one triggered price move."""

    inserted_id: str = ""
    duplicate: bool = False
    found_event: bool = False
    futu_items: int = 0
    score: float = 0.0
    error: str = ""


class PriceMoveTracker:
    """Pure price-window and cooldown state machine for one process."""

    def __init__(self, settings: Dict) -> None:
        self.window_seconds = float(settings["window_minutes"] * 60)
        self.threshold_pct = float(settings["threshold_pct"])
        self.retrigger_pct = float(settings["retrigger_pct"])
        self.cooldown_seconds = float(settings["cooldown_minutes"] * 60)
        self.states: Dict[str, AssetPriceState] = {}

    def state_for(self, contract: BinanceContract) -> AssetPriceState:
        return self.states.setdefault(contract.symbol, AssetPriceState())

    def evaluate(
        self,
        contract: BinanceContract,
        price: float,
        observed_at: datetime,
    ) -> Optional[PriceMoveTrigger]:
        """Record a midpoint price and return a trigger only when its gates open."""
        if not math.isfinite(price) or price <= 0:
            return None
        timestamp = observed_at.timestamp()
        state = self.state_for(contract)
        history = state.samples

        if history and timestamp < history[-1][0]:
            return None
        if history and timestamp == history[-1][0]:
            history[-1] = (timestamp, price)
        else:
            history.append((timestamp, price))

        cutoff = timestamp - self.window_seconds
        # Keep the newest observation at or before the exact window boundary.
        while len(history) >= 2 and history[1][0] <= cutoff:
            history.popleft()

        reference_price: Optional[float] = None
        if history and history[0][0] <= cutoff:
            if cutoff - history[0][0] <= READY_GRACE_SECONDS:
                reference_price = history[0][1]

        change_pct = (
            ((price - reference_price) / reference_price) * 100.0 if reference_price else 0.0
        )

        if state.in_flight:
            return None

        elapsed = timestamp - state.last_trigger_at if state.last_trigger_at is not None else None
        if elapsed is not None and elapsed < self.cooldown_seconds:
            if state.last_trigger_price is None:
                return None
            incremental_pct = (price - state.last_trigger_price) / state.last_trigger_price * 100.0
            if abs(incremental_pct) < self.retrigger_pct:
                return None
            reason = "incremental_move"
            effective_change = incremental_pct
            effective_reference = state.last_trigger_price
        else:
            if reference_price is None or abs(change_pct) <= self.threshold_pct:
                return None
            reason = "one_hour_move"
            effective_change = change_pct
            effective_reference = reference_price

        state.last_trigger_at = timestamp
        state.last_trigger_price = price
        return PriceMoveTrigger(
            contract=contract,
            current_price=price,
            reference_price=effective_reference,
            change_pct=effective_change,
            observed_at=observed_at.astimezone(timezone.utc),
            reason=reason,
        )


def parse_binance_contracts(payload: Dict[str, Any]) -> Dict[str, BinanceContract]:
    """Select eligible Binance perpetuals plus BTC/ETH from exchangeInfo."""
    contracts: Dict[str, BinanceContract] = {}
    rows = payload.get("symbols")
    if not isinstance(rows, list):
        return contracts

    for row in rows:
        if not isinstance(row, dict) or row.get("status") != "TRADING":
            continue
        symbol = str(row.get("symbol") or "").strip().upper()
        quote = str(row.get("quoteAsset") or "").strip().upper()
        base = str(row.get("baseAsset") or "").strip().upper()
        if not symbol or quote != "USDT":
            continue

        if symbol in {"BTCUSDT", "ETHUSDT"}:
            if (
                row.get("contractType") == "PERPETUAL"
                and row.get("underlyingType") == "COIN"
                and base in {"BTC", "ETH"}
            ):
                contracts[symbol] = BinanceContract(
                    asset=f"CRYPTO:{base}", symbol=symbol, kind="crypto"
                )
            continue

        if row.get("contractType") != "TRADIFI_PERPETUAL" or row.get("underlyingType") != "EQUITY":
            continue
        asset = normalize_asset(f"US:{base}")
        if asset and asset not in LEVERAGED_OR_INVERSE_ETF_ASSETS:
            contracts[symbol] = BinanceContract(asset=asset, symbol=symbol, kind="stock")
    return contracts


async def discover_binance_contracts(
    settings: Dict,
) -> Dict[str, BinanceContract]:
    """Load the current equity and BTC/ETH perpetual contract universe."""
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
        async with session.get(settings["exchange_info_url"]) as response:
            if response.status != 200:
                body = await response.text()
                raise RuntimeError(f"Binance exchangeInfo error {response.status}: {body[:300]}")
            payload = await response.json()
    return parse_binance_contracts(payload)


def resolve_price_event_futu_symbol(asset: str, settings: Dict) -> str:
    """Map an asset to Futu only when the symbol names that exact instrument.

    Futu's ``-US`` suffix denotes a US-listed security. In particular,
    ``BTC-US`` and ``ETH-US`` are Grayscale trusts, not spot BTC or ETH, so
    crypto assets require an explicit mapping rather than a guessed suffix.
    """
    canonical = normalize_asset(asset)
    if not canonical:
        return ""
    configured = dict(settings.get("futu_symbol_map") or {})
    if canonical in configured:
        return configured[canonical]
    return resolve_futu_symbol(canonical, configured)


def _output_schema() -> Dict[str, Any]:
    """Structured output matching ``prompts/price_move_event.md``."""
    string = {"type": "string"}
    string_array = {"type": "array", "items": string}
    score = {"type": "integer", "minimum": 0, "maximum": 100}
    fields = {
        "link": string,
        "title_zh": string,
        "title_en": string,
        "summary_zh": string,
        "summary_en": string,
        "keywords_zh": string_array,
        "keywords_en": string_array,
        "score": score,
        "quality_score": score,
        "interest_score": score,
        "assets": string_array,
        "direction": {"type": "string", "enum": ["bullish", "bearish", "neutral"]},
        "sectors": string_array,
        "region": {
            "type": ["string", "null"],
            "enum": ["GLOBAL", "CN", "JP", "EU", None],
        },
        "is_aggregate": {"type": "boolean"},
        "is_low_content": {"type": "boolean"},
        "is_low_value": {"type": "boolean"},
    }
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
                    "required": list(fields),
                    "properties": fields,
                },
            }
        },
    }


def _prompt_path(config: Dict, settings: Dict) -> str:
    from pathlib import Path

    path = Path(settings["prompt"])
    return str(path if path.is_absolute() else PROJECT_ROOT / path)


def _recent_futu_items(
    items: List[FutuNewsItem],
    *,
    trigger_at: datetime,
    settings: Dict,
) -> List[FutuNewsItem]:
    cutoff = trigger_at - timedelta(minutes=settings["lookback_minutes"])
    recent = [
        item
        for item in items
        if item.published_at is None
        or cutoff <= item.published_at.astimezone(timezone.utc) <= trigger_at
    ]
    return sorted(
        recent,
        key=lambda item: (
            item.published_at or datetime.min.replace(tzinfo=timezone.utc),
            item.id,
        ),
        reverse=True,
    )[: settings["max_futu_items"]]


def _log_text(value: object, limit: int = 240) -> str:
    """Keep free-form log fields useful without allowing multi-line noise."""
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        text = f"{text[:limit]}..."
    return repr(text)


def _log_price_event_outcome(
    trigger: PriceMoveTrigger,
    result: PriceEventResult,
    *,
    direction: str,
    futu_error: str = "",
    title: str = "",
) -> None:
    """Write one review line for a triggered asset and its final disposition."""
    if result.inserted_id:
        outcome = "inserted"
    elif result.duplicate:
        outcome = "duplicate"
    elif result.found_event and result.error:
        outcome = "rejected"
    elif result.error:
        outcome = "error"
    else:
        outcome = "no_event"

    fields = [
        "price event",
        f"asset={trigger.contract.asset}",
        f"symbol={trigger.contract.symbol}",
        f"price={trigger.current_price:.8g}",
        f"move={trigger.change_pct:+.2f}%",
        f"trigger={trigger.reason}",
        f"direction={direction or 'none'}",
        f"outcome={outcome}",
        f"futu_refs={result.futu_items}",
    ]
    if result.score:
        fields.append(f"score={result.score:.1f}")
    if result.inserted_id:
        fields.append(f"signal_id={result.inserted_id}")
    if futu_error:
        fields.append(f"futu_error={_log_text(futu_error, 180)}")
    if result.error:
        fields.append(f"error={_log_text(result.error, 240)}")
    if title:
        fields.append(f"title={_log_text(title)}")

    level = logging.WARNING if outcome in {"error", "rejected"} else logging.INFO
    logger.log(
        level,
        " ".join(fields),
        extra={"pipeline": "price_move_events"},
    )


def _trigger_entry(trigger: PriceMoveTrigger, settings: Dict) -> Dict[str, Any]:
    contract = trigger.contract
    one_hour = trigger.reason == "one_hour_move"
    facts = {
        "asset": contract.asset,
        "binance_symbol": contract.symbol,
        "current_price": trigger.current_price,
        "baseline": "one_hour" if one_hour else "last_trigger",
        "baseline_price": trigger.reference_price,
        "move_pct": round(trigger.change_pct, 4),
        "window_minutes": settings["window_minutes"] if one_hour else None,
        "trigger_reason": trigger.reason,
        "triggered_at": trigger.observed_at.isoformat().replace("+00:00", "Z"),
        "expected_direction": trigger.expected_direction,
        "event_lookback_minutes": settings["lookback_minutes"],
    }
    return {
        "link": TRIGGER_LINK,
        "title": f"MARKET_MOVE_TRIGGER {contract.asset}",
        "source": "Binance Futures price stream",
        "published": facts["triggered_at"],
        "content": json.dumps(facts, ensure_ascii=False),
        "assets": [contract.asset],
        "sectors": ["股票" if contract.kind == "stock" else "加密货币"],
    }


def _prompt_entries(
    trigger: PriceMoveTrigger,
    futu_items: List[FutuNewsItem],
    settings: Dict,
) -> Tuple[List[Dict[str, Any]], Dict[str, Optional[FutuNewsItem]]]:
    entries = [_trigger_entry(trigger, settings)]
    by_link: Dict[str, Optional[FutuNewsItem]] = {TRIGGER_LINK: None}
    for index, item in enumerate(futu_items, 1):
        link = f"futu-{index}"
        entries.append(
            {
                "link": link,
                "title": item.title,
                "source": "Futu",
                "published": (
                    item.published_at.isoformat().replace("+00:00", "Z")
                    if item.published_at
                    else ""
                ),
                "content": item.content or item.title,
                "assets": [trigger.contract.asset],
                "sectors": ["股票" if trigger.contract.kind == "stock" else "加密货币"],
            }
        )
        by_link[link] = item
    return entries, by_link


def _build_prompt(
    config: Dict,
    settings: Dict,
    sectors: List[Dict],
    entries: List[Dict[str, Any]],
) -> str:
    return _build_batch_prompt(
        entries,
        _prompt_path(config, settings),
        preferences=str(config.get("personal_preferences") or ""),
        output_language_instruction=(
            "Output natural-language fields in both Simplified Chinese and English. "
            "Use title_zh, summary_zh and keywords_zh for Simplified Chinese, and "
            "title_en, summary_en and keywords_en for English. Keep JSON keys exactly "
            "as specified. Do not return plain title, summary or keywords fields. "
            "Asset identifiers and sector names are always language-independent."
        ),
        sectors=sectors,
    )


async def _fetch_futu_items(
    trigger: PriceMoveTrigger,
    *,
    settings: Dict,
    client: FutuNewsClient,
) -> Tuple[List[FutuNewsItem], str]:
    symbol = resolve_price_event_futu_symbol(trigger.contract.asset, settings)
    if not symbol:
        return [], "no Futu symbol mapping"
    fetched = await client.fetch(symbol)
    if fetched.status != "success":
        return [], fetched.error or fetched.status
    recent = _recent_futu_items(fetched.items, trigger_at=trigger.observed_at, settings=settings)
    return recent, ""


def _select_event(
    merged: List[Dict[str, Any]],
    *,
    trigger: PriceMoveTrigger,
    candidates: Dict[str, Optional[FutuNewsItem]],
) -> Optional[Dict[str, Any]]:
    expected = trigger.expected_direction
    valid = []
    for item in merged:
        if not item.get("scored_ok"):
            continue
        if item.get("direction") != expected:
            continue
        if item.get("is_aggregate") or item.get("is_low_content") or item.get("is_low_value"):
            continue
        if float(item.get("score") or 0.0) < 81.0:
            continue
        if trigger.contract.asset not in (item.get("assets") or []):
            continue
        if item.get("link") not in candidates:
            continue
        valid.append(item)
    if not valid:
        return None
    return max(
        valid,
        key=lambda item: (
            float(item.get("score") or 0.0),
            bool(item.get("url")),
            candidates[item["link"]] is not None,
        ),
    )


async def analyze_price_move(
    config: Dict,
    trigger: PriceMoveTrigger,
    *,
    futu_items: List[FutuNewsItem],
    settings: Dict,
    sectors: List[Dict],
) -> Optional[Dict[str, Any]]:
    """Use Futu as reference and search for the newest causal event."""
    entries, candidates = _prompt_entries(trigger, futu_items, settings)
    prompt = _build_prompt(config, settings, sectors, entries)
    response = await call_xai_responses(
        prompt,
        config=config,
        settings=settings,
        schema=_output_schema(),
        schema_name="price_move_event",
    )
    raw_items = response.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("price-move Grok response contains no items array")
    parsed = _parse_score_response(json.dumps(response, ensure_ascii=False))
    merged = _merge_scores(
        entries,
        parsed,
        sectors,
        output_language=get_output_language(config),
    )
    selected = _select_event(merged, trigger=trigger, candidates=candidates)
    if selected is None:
        return None
    selected["futu_item"] = candidates.get(selected["link"])
    return selected


async def _persist_event(
    session: Session,
    config: Dict,
    trigger: PriceMoveTrigger,
    selected: Dict[str, Any],
    *,
    now: datetime,
) -> PriceEventResult:
    """Run URL/BM25 dedup and store one confirmed event as a normal signal."""
    futu_item = selected.get("futu_item")
    asset = trigger.contract.asset
    assets = [asset, *[value for value in selected.get("assets") or [] if value != asset]]
    main_locale = get_output_language(config)
    generated_content = str(selected.get(f"summary_{main_locale}") or "")
    content = futu_item.content if futu_item and futu_item.content else generated_content
    raw_url = futu_item.url if futu_item else ""
    published_at = (
        futu_item.published_at if futu_item and futu_item.published_at is not None else now
    )
    candidate = {
        **selected,
        "url": raw_url or None,
        "content": content,
        "assets": assets,
        "source": PRICE_EVENT_SOURCE_NAME,
        "published": published_at,
    }
    prepared = prepare_candidate(candidate)
    if prepared is None:
        return PriceEventResult(found_event=True, error="invalid Futu source URL")

    corpus_stats = build_corpus_stats(session, config)
    duplicate, _decision = await apply_dedup(session, config, prepared, corpus_stats=corpus_stats)
    if duplicate:
        return PriceEventResult(
            duplicate=True,
            found_event=True,
            score=float(prepared.get("score") or 0.0),
        )

    batch_id = f"{now.strftime('%Y%m%dT%H%M%S')}-price"
    score = float(prepared.get("score") or 0.0)
    values = {
        "url": prepared["canonical_url"] or None,
        "url_hash": prepared["url_hash"],
        "source_urls": [prepared["canonical_url"]] if prepared["canonical_url"] else [],
        "title": prepared.get("title") or "",
        "summary": prepared.get("summary") or "",
        "content": prepared.get("content") or "",
        "title_search": prepared["title_search"],
        "summary_search": prepared.get("summary_search", ""),
        "keywords_search": prepared.get("keywords_search", ""),
        "content_search": prepared["content_search"],
        "keywords": list(prepared.get("keywords") or []),
        "source_name": PRICE_EVENT_SOURCE_NAME,
        "published_at": published_at.astimezone(timezone.utc),
        "first_seen_at": now,
        "batch_id": batch_id,
        "score": score,
        "final_score": calculate_final_score(
            score,
            assets=assets,
            first_seen_at=now,
            source_name=PRICE_EVENT_SOURCE_NAME,
            text=f"{prepared.get('title') or ''} {prepared.get('content') or ''}",
            config=config,
        ),
        "sectors": list(prepared.get("sectors") or []),
        "assets": assets,
        "direction": prepared.get("direction") or "neutral",
        "region": prepared.get("region"),
        "signal_type": "news",
        "origin": ORIGIN_MASTER,
        "reported_by": SYSTEM_REPORTER,
        "is_github": False,
    }
    row = insert_signal(session, values)
    session.flush()
    refresh_sqlite_fts(session, [row.url_hash])
    store_scored_translations(
        session,
        row.id,
        prepared,
        main_locale=main_locale,
    )
    return PriceEventResult(
        inserted_id=row.id,
        found_event=True,
        score=score,
    )


async def investigate_price_move(
    config: Dict,
    trigger: PriceMoveTrigger,
    *,
    futu_client: FutuNewsClient,
    futu_lock: Optional[asyncio.Lock] = None,
    on_inserted: Optional[Callable[[List[str]], Awaitable[None]]] = None,
) -> PriceEventResult:
    """Fetch Futu first, then ask Grok and persist a confirmed event."""
    from src.db.repositories import enabled_sector_specs
    from src.db.session import session_scope

    settings = get_price_move_events_config(config)
    futu_items: List[FutuNewsItem] = []
    futu_error = ""
    try:
        if futu_lock is None:
            futu_items, futu_error = await _fetch_futu_items(
                trigger, settings=settings, client=futu_client
            )
        else:
            async with futu_lock:
                futu_items, futu_error = await _fetch_futu_items(
                    trigger, settings=settings, client=futu_client
                )
    except Exception as exc:  # noqa: BLE001 - Grok still gets the price trigger
        futu_error = f"{type(exc).__name__}: {exc}"
    try:
        with session_scope() as session:
            sectors = enabled_sector_specs(session)
        selected = await analyze_price_move(
            config,
            trigger,
            futu_items=futu_items,
            settings=settings,
            sectors=sectors,
        )
        if selected is None:
            result = PriceEventResult(found_event=False, futu_items=len(futu_items))
            _log_price_event_outcome(
                trigger,
                result,
                direction="none",
                futu_error=futu_error,
            )
            return result
        with session_scope() as session:
            result = await _persist_event(
                session,
                config,
                trigger,
                selected,
                now=datetime.now(timezone.utc),
            )
    except Exception as exc:  # noqa: BLE001 - one trigger must not stop the stream
        result = PriceEventResult(
            futu_items=len(futu_items),
            error=f"{type(exc).__name__}: {exc}",
        )
        _log_price_event_outcome(
            trigger,
            result,
            direction="unknown",
            futu_error=futu_error,
        )
        return result

    result.futu_items = len(futu_items)
    main_locale = get_output_language(config)
    selected_title = str(
        selected.get(f"title_{main_locale}")
        or selected.get("title_en")
        or selected.get("title")
        or ""
    )
    _log_price_event_outcome(
        trigger,
        result,
        direction=str(selected.get("direction") or "neutral"),
        futu_error=futu_error,
        title=selected_title,
    )
    if result.inserted_id and on_inserted is not None:
        await on_inserted([result.inserted_id])
    return result


class PriceMoveEventRuntime:
    """Long-lived Binance subscription and per-asset analysis coordinator."""

    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._analysis_tasks: set[asyncio.Task] = set()
        self._contracts: Dict[str, BinanceContract] = {}
        self._tracker: Optional[PriceMoveTracker] = None
        self._futu_client: Optional[FutuNewsClient] = None
        self._futu_lock: Optional[asyncio.Lock] = None
        self._analysis_semaphore: Optional[asyncio.Semaphore] = None
        self._on_inserted: Optional[Callable[[List[str]], Awaitable[None]]] = None
        self._runtime_config: Optional[Dict] = None

    def start(
        self,
        config: Dict,
        *,
        on_inserted: Optional[Callable[[List[str]], Awaitable[None]]] = None,
    ) -> None:
        settings = get_price_move_events_config(config)
        if not settings["enabled"] or self._task is not None:
            return
        self._tracker = PriceMoveTracker(settings)
        self._futu_client = FutuNewsClient(
            timeout=settings["futu_timeout"],
            node_binary=settings["futu_node_binary"],
        )
        self._futu_lock = asyncio.Lock()
        self._analysis_semaphore = asyncio.Semaphore(settings["max_concurrent_analyses"])
        self._on_inserted = on_inserted
        self._runtime_config = config
        self._task = asyncio.create_task(self._run_forever(config))

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        pending = list(self._analysis_tasks)
        for child in pending:
            child.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._analysis_tasks.clear()

    async def _refresh_contracts(self, settings: Dict) -> None:
        discovered = await discover_binance_contracts(settings)
        if not discovered:
            raise RuntimeError("Binance exchangeInfo returned no eligible contracts")
        self._contracts = discovered
        logger.info(
            "price move contracts refreshed equities=%d total=%d",
            sum(item.kind == "stock" for item in discovered.values()),
            len(discovered),
        )

    async def _run_forever(self, config: Dict) -> None:
        settings = get_price_move_events_config(config)
        backoff = 5
        while True:
            try:
                if not self._contracts:
                    await self._refresh_contracts(settings)
                await self._stream_once(settings)
                backoff = 5
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reconnect forever
                logger.warning(
                    "price move stream unavailable; reconnecting in %ss: %s",
                    backoff,
                    exc,
                )
            await asyncio.sleep(backoff)
            backoff = min(60, backoff * 2)

    async def _stream_once(self, settings: Dict) -> None:
        import aiohttp

        streams = [
            f"{contract.symbol.lower()}@bookTicker"
            for contract in sorted(self._contracts.values(), key=lambda item: item.symbol)
        ]
        if not streams:
            raise RuntimeError("no Binance contracts available for subscription")
        if len(streams) > MAX_STREAMS_PER_CONNECTION:
            raise RuntimeError(
                f"Binance subscription has {len(streams)} streams; "
                f"the per-connection limit is {MAX_STREAMS_PER_CONNECTION}"
            )

        timeout = aiohttp.ClientTimeout(total=None, sock_connect=15)
        refresh_at = time.monotonic() + settings["contract_refresh_minutes"] * 60
        stream_url = _combined_stream_url(settings["market_stream_url"], streams)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            async with session.ws_connect(
                stream_url,
                heartbeat=20,
                receive_timeout=60,
            ) as websocket:
                logger.info(
                    "price move Binance bookTicker subscription connected streams=%d",
                    len(streams),
                )
                async for message in websocket:
                    if message.type == aiohttp.WSMsgType.TEXT:
                        self._handle_payload(message.data)
                    elif message.type in {
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSED,
                        aiohttp.WSMsgType.CLOSING,
                    }:
                        break
                    elif message.type == aiohttp.WSMsgType.ERROR:
                        raise RuntimeError(f"Binance WebSocket error: {websocket.exception()}")
                    if time.monotonic() >= refresh_at:
                        try:
                            await self._refresh_contracts(settings)
                        except Exception as exc:  # noqa: BLE001 - old universe remains valid
                            logger.warning(
                                "price move contract refresh failed; keeping current universe: %s",
                                exc,
                            )
                            refresh_at = (
                                time.monotonic() + settings["contract_refresh_minutes"] * 60
                            )
                        else:
                            # Reconnect after a successful catalogue refresh so
                            # the subscription set matches the new contract list.
                            return

    def _handle_payload(self, payload: str) -> None:
        try:
            rows = json.loads(payload)
        except json.JSONDecodeError:
            logger.debug("price move ignored malformed Binance payload")
            return
        if isinstance(rows, dict):
            # Raw ``/ws`` subscriptions can wrap each event as {stream, data}.
            data = rows.get("data")
            if isinstance(data, dict):
                rows = [data]
            else:
                # Subscription acknowledgements and control frames.
                return
        if not isinstance(rows, list):
            return
        for row in rows:
            if not isinstance(row, dict):
                continue
            symbol = str(row.get("s") or "").upper()
            contract = self._contracts.get(symbol)
            if contract is None:
                continue
            try:
                bid = float(row.get("b"))
                ask = float(row.get("a"))
                if bid <= 0 or ask <= 0 or ask < bid:
                    continue
                price = (bid + ask) / 2.0
                event_ms = int(row.get("E") or row.get("T") or time.time() * 1000)
            except (TypeError, ValueError):
                continue
            observed_at = datetime.fromtimestamp(event_ms / 1000, tz=timezone.utc)
            assert self._tracker is not None
            trigger = self._tracker.evaluate(contract, price, observed_at)
            if trigger is not None:
                self._dispatch(trigger)

    def _dispatch(self, trigger: PriceMoveTrigger) -> None:
        assert self._tracker is not None
        state = self._tracker.state_for(trigger.contract)
        state.in_flight = True
        task = asyncio.create_task(self._process_trigger(trigger, state))
        self._analysis_tasks.add(task)
        task.add_done_callback(self._analysis_tasks.discard)

    async def _process_trigger(
        self,
        trigger: PriceMoveTrigger,
        state: AssetPriceState,
    ) -> None:
        assert self._analysis_semaphore is not None
        assert self._futu_lock is not None
        assert self._futu_client is not None
        try:
            async with self._analysis_semaphore:
                await investigate_price_move(
                    self._runtime_config or {},
                    trigger,
                    futu_client=self._futu_client,
                    futu_lock=self._futu_lock,
                    on_inserted=self._on_inserted,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - isolate one asset
            logger.error(
                "price event asset=%s price=%.8g move=%+.2f%% trigger=%s "
                "direction=unknown outcome=error error=%s",
                trigger.contract.asset,
                trigger.current_price,
                trigger.change_pct,
                trigger.reason,
                _log_text(f"{type(exc).__name__}: {exc}", 240),
                extra={"pipeline": "price_move_events"},
            )
        finally:
            state.in_flight = False


__all__ = [
    "BinanceContract",
    "PriceEventResult",
    "PriceMoveEventRuntime",
    "PriceMoveTracker",
    "PriceMoveTrigger",
    "analyze_price_move",
    "discover_binance_contracts",
    "investigate_price_move",
    "parse_binance_contracts",
    "resolve_price_event_futu_symbol",
]
