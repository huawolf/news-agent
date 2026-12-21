"""Canonical market-qualified asset identifiers.

The database, prompts, APIs and watchlists all use one stable form:
``MARKET:SYMBOL``.  Broker-specific forms such as ``02228-HK`` belong to
adapters and never enter the core data model.
"""
from __future__ import annotations

import re
from typing import Iterable, List, Optional


MAX_ASSETS = 5

SPECIAL_MARKETS = frozenset({"CRYPTO", "COMMODITY", "INDEX", "MACRO"})

# Market names are country/region level for stocks so one listing has one
# identity across data providers. Exchange names are accepted as input aliases.
MARKET_ALIASES = {
    "US": "US",
    "NASDAQ": "US",
    "NYSE": "US",
    "AMEX": "US",
    "HK": "HK",
    "HKEX": "HK",
    "SEHK": "HK",
    "CN": "CN",
    "SSE": "CN",
    "SH": "CN",
    "SS": "CN",
    "SZSE": "CN",
    "SZ": "CN",
    "BSE": "CN",
    "BJ": "CN",
    "JP": "JP",
    "TSE": "JP",
    "TYO": "JP",
    "KR": "KR",
    "KOSPI": "KR",
    "KOSDAQ": "KR",
    "KRX": "KR",
    "TW": "TW",
    "TWSE": "TW",
    "TPEX": "TW",
    "SG": "SG",
    "SGX": "SG",
    "AU": "AU",
    "ASX": "AU",
    "GB": "GB",
    "UK": "GB",
    "LSE": "GB",
    "DE": "DE",
    "XETRA": "DE",
    "XETR": "DE",
    "FR": "FR",
    "NL": "NL",
    "CH": "CH",
    "CA": "CA",
    "IN": "IN",
    "BR": "BR",
}

# Legacy exchange suffixes accepted while old clients and configuration files
# converge on the canonical form.
LEGACY_SUFFIX_MARKETS = {
    **MARKET_ALIASES,
    "T": "JP",
    "KS": "KR",
    "KQ": "KR",
    "TWSE": "TW",
    "TWO": "TW",
    "AX": "AU",
    "L": "GB",
    "PA": "FR",
    "AS": "NL",
    "SW": "CH",
    "TO": "CA",
}

CRYPTO_SYMBOLS = frozenset(
    {
        "AAVE",
        "ADA",
        "ANT",
        "APT",
        "ARB",
        "ATOM",
        "AVAX",
        "BCH",
        "BNB",
        "BTC",
        "DOGE",
        "DOT",
        "ETC",
        "ETH",
        "FIL",
        "ICP",
        "LINK",
        "LTC",
        "NEAR",
        "OP",
        "PEPE",
        "POL",
        "SOL",
        "SUI",
        "TON",
        "TRX",
        "UNI",
        "USDC",
        "USDT",
        "XLM",
        "XRP",
    }
)

COMMODITY_SYMBOLS = frozenset(
    {
        "BRENT",
        "COPPER",
        "CRUDEOIL",
        "GASOLINE",
        "GOLD",
        "HEATINGOIL",
        "NATURALGAS",
        "PALLADIUM",
        "PLATINUM",
        "SILVER",
        "WHEAT",
    }
)

INDEX_SYMBOLS = frozenset(
    {"AICHAIP", "DJI", "NASDAQ100", "PHLXSEMI", "SP500"}
)

MACRO_SYMBOLS = frozenset(
    {"DXY", "EURUSD", "US10Y", "US2Y", "US30Y", "USDJPY", "VIX"}
)

_CODE_RE = re.compile(r"[A-Z0-9](?:[A-Z0-9.-]*[A-Z0-9])?")


def _normalize_market(raw: object) -> str:
    value = str(raw or "").strip().upper()
    if not value:
        return ""
    if value in SPECIAL_MARKETS:
        return value
    if value in MARKET_ALIASES:
        return MARKET_ALIASES[value]
    if re.fullmatch(r"[A-Z]{2,12}", value):
        return value
    return ""


def _normalize_code(market: str, raw: object) -> str:
    code = str(raw or "").strip().upper()
    if not code or len(code) > 32:
        return ""
    if market == "HK":
        if not code.isdigit() or len(code) > 5:
            return ""
        return code.zfill(5)
    if market == "CN":
        if not code.isdigit() or len(code) != 6:
            return ""
        return code
    if not _CODE_RE.fullmatch(code):
        return ""
    return code


def _legacy_suffix(raw: str) -> tuple[str, str]:
    """Split recognised provider suffixes such as ``2228.HK`` or ``6806.T``."""
    for separator in (".", "-"):
        if separator not in raw:
            continue
        symbol, suffix = raw.rsplit(separator, 1)
        market = LEGACY_SUFFIX_MARKETS.get(suffix)
        if symbol and market:
            return market, symbol
    return "", ""


def _inferred_special_market(
    symbol: str,
    *,
    asset_class: str = "",
    sectors: Iterable[str] = (),
) -> str:
    normalized_class = str(asset_class or "").strip().lower()
    sector_names = {str(value).strip() for value in sectors or ()}
    if normalized_class in {"crypto", "cryptocurrency"}:
        return "CRYPTO"
    if normalized_class in {"commodity", "commodities"}:
        return "COMMODITY"
    if symbol in INDEX_SYMBOLS:
        return "INDEX"
    if symbol in MACRO_SYMBOLS:
        return "MACRO"
    if normalized_class == "stock":
        return ""
    has_stock = "股票" in sector_names
    has_crypto = "加密货币" in sector_names
    has_commodity = "大宗商品" in sector_names
    if has_stock and not has_crypto and not has_commodity:
        return ""
    if has_crypto and not has_stock:
        return "CRYPTO"
    if has_commodity and not has_stock:
        return "COMMODITY"
    if symbol in CRYPTO_SYMBOLS:
        return "CRYPTO"
    if symbol in COMMODITY_SYMBOLS:
        return "COMMODITY"
    return ""


def normalize_asset(
    raw: object,
    *,
    asset_class: str = "",
    sectors: Iterable[str] = (),
) -> Optional[str]:
    """Return one canonical identifier, or ``None`` when it is not usable.

    New prompts and writers must emit ``MARKET:SYMBOL`` directly.  The legacy
    branches keep config files, older slavers and pre-migration rows readable
    while they are converted to the same form.
    """
    if not isinstance(raw, str):
        return None
    value = "".join("" if char == "$" else char for char in raw.strip())
    value = "".join(value.split()).upper()
    if not value or len(value) > 48 or not value.isascii():
        return None

    if ":" in value:
        raw_market, raw_code = value.split(":", 1)
        market = _normalize_market(raw_market)
        code = _normalize_code(market, raw_code)
        return f"{market}:{code}" if market and code else None

    suffix_market, suffix_code = _legacy_suffix(value)
    if suffix_market:
        market = _normalize_market(suffix_market)
        code = _normalize_code(market, suffix_code)
        return f"{market}:{code}" if market and code else None

    special = _inferred_special_market(
        value, asset_class=asset_class, sectors=sectors
    )
    if special:
        code = _normalize_code(special, value)
        return f"{special}:{code}" if code else None

    if value.isdigit():
        if len(value) <= 5:
            code = _normalize_code("HK", value)
            return f"HK:{code}" if code else None
        if len(value) == 6:
            code = _normalize_code("CN", value)
            return f"CN:{code}" if code else None
        return None

    if re.fullmatch(r"[A-Z][A-Z0-9.-]{0,31}", value):
        code = _normalize_code("US", value)
        return f"US:{code}" if code else None
    return None


def normalize_assets(
    assets: object,
    limit: int = MAX_ASSETS,
    *,
    asset_class: str = "",
    sectors: Iterable[str] = (),
) -> List[str]:
    """Normalize, deduplicate and cap an asset list."""
    if not isinstance(assets, list):
        return []

    sector_values = tuple(sectors or ())
    normalized: List[str] = []
    for raw in assets:
        asset = normalize_asset(
            raw, asset_class=asset_class, sectors=sector_values
        )
        if asset and asset not in normalized:
            normalized.append(asset)
            if len(normalized) >= limit:
                break
    return normalized


def split_asset_id(asset: str) -> tuple[str, str]:
    """Split a valid canonical identifier into ``(market, symbol)``."""
    normalized = normalize_asset(asset)
    if not normalized:
        return "", ""
    market, symbol = normalized.split(":", 1)
    return market, symbol


__all__ = [
    "MAX_ASSETS",
    "MARKET_ALIASES",
    "normalize_asset",
    "normalize_assets",
    "split_asset_id",
]
