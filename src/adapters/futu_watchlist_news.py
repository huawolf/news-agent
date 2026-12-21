"""Anonymous Futu stock-news client for the watchlist batch pipeline."""
from __future__ import annotations

import asyncio
import hashlib
import http.cookiejar
import json
import logging
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from src.assets import normalize_asset, split_asset_id

logger = logging.getLogger(__name__)

FUTU_NEWS_URL = "https://www.futunn.com/stock/{symbol}/news"
WAF_TOKEN_MARKER = "wafToken"
RATE_LIMIT_MARKERS = ("Page403", "访问频繁")
FUTU_MARKETS = frozenset({"US", "HK", "CN", "JP", "SG", "AU", "MY", "CA"})


@dataclass(slots=True)
class FutuNewsItem:
    """One article embedded in a Futu stock-news page."""

    id: str
    url: str
    title: str
    content: str
    source: str
    published_at: Optional[datetime]


@dataclass(slots=True)
class FutuNewsResult:
    """Typed retrieval outcome so callers can distinguish retry from absence."""

    status: str
    items: List[FutuNewsItem]
    error: str = ""


class FutuWafError(RuntimeError):
    """The Futu page required a WAF challenge that could not be solved."""


def normalize_epoch_seconds(value: Any) -> Optional[int]:
    """Normalize Futu second, millisecond, or microsecond epochs to seconds."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    if number >= 1e15:
        number /= 1_000_000.0
    elif number >= 1e12:
        number /= 1_000.0
    if not 946684800 <= number <= 4102444800:
        return None
    return int(number)


def resolve_futu_symbol(asset: str, symbol_map: Optional[Dict[str, str]] = None) -> str:
    """Resolve a canonical news-agent asset to a portable Futu symbol.

    Explicit mappings win. Market codes supported by Futu are appended to the
    canonical symbol, for example ``HK:02228`` becomes ``02228-HK``. Non-stock
    identities and markets without a known Futu mapping are rejected.
    """
    canonical = normalize_asset(asset)
    if not canonical:
        return ""
    configured = {}
    for key, value in (symbol_map or {}).items():
        configured_key = normalize_asset(key) or str(key or "").strip().upper()
        configured_value = str(value or "").strip().upper()
        if configured_key and configured_value:
            configured[configured_key] = configured_value
    if canonical in configured:
        return configured[canonical]
    market, symbol = split_asset_id(canonical)
    if market in FUTU_MARKETS:
        return f"{symbol}-{market}"
    return ""


def _node_binary(configured: str = "") -> str:
    candidate = str(configured or "node").strip() or "node"
    resolved = shutil.which(candidate)
    if resolved:
        return resolved
    raise FutuWafError(f"JavaScript runtime not found: {candidate}")


def _solve_waf_challenge(script_code: str, *, node_binary: str = "") -> str:
    """Evaluate the page's anonymous WAF challenge and return its cookie."""
    clean_code = re.sub(r"^\s*try\s*\{", "", script_code)
    clean_code = re.sub(r"\}\s*catch\s*\(e\)\s*\{[\s\S]*\}\s*$", "", clean_code)
    runner = f"""
    let capturedCookie = "";
    global.window = global;
    global.document = {{
      set cookie(val) {{ capturedCookie = val; }},
      get cookie() {{ return capturedCookie; }}
    }};
    global.sessionStorage = {{ getItem: () => null, setItem: () => {{}} }};
    window.location = {{ reload: () => {{}} }};
    try {{
      {clean_code}
      console.log("WAF_COOKIE:" + capturedCookie);
    }} catch (error) {{
      console.error(error);
    }}
    """
    executable = _node_binary(node_binary)
    try:
        process = subprocess.run(
            [executable],
            input=runner,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise FutuWafError(f"WAF challenge execution failed: {exc}") from exc
    for line in process.stdout.splitlines():
        if line.startswith("WAF_COOKIE:"):
            value = line.removeprefix("WAF_COOKIE:").strip()
            if value:
                return value
    raise FutuWafError("WAF challenge did not produce a cookie")


def _parse_stock_page(html: str) -> Optional[List[Dict[str, Any]]]:
    marker = "window.__INITIAL_STATE__="
    start = html.find(marker)
    if start < 0:
        return None
    end = html.find(";(function()", start)
    if end < 0:
        return None
    try:
        payload = json.loads(html[start + len(marker) : end])
    except json.JSONDecodeError:
        return None
    stock_news = payload.get("stock_news")
    if not isinstance(stock_news, dict):
        return []
    rows = stock_news.get("list")
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


class FutuNewsClient:
    """One process-local anonymous HTTP session for sequential Futu requests."""

    def __init__(self, *, timeout: float = 10.0, node_binary: str = "") -> None:
        self.timeout = max(1.0, float(timeout))
        self.node_binary = str(node_binary or "")
        self.cookie_jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookie_jar)
        )
        self.opener.addheaders = [
            (
                "User-Agent",
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            ),
            ("Accept-Language", "zh-CN,zh;q=0.9"),
            ("Referer", "https://www.futunn.com/"),
        ]
        self._warmed_at = 0.0

    def _ensure_session(self) -> None:
        has_device_cookie = any(
            cookie.name == "cipher_device_id" for cookie in self.cookie_jar
        )
        if has_device_cookie and time.time() - self._warmed_at < 1800:
            return
        try:
            with self.opener.open("https://www.futunn.com/", timeout=self.timeout) as response:
                response.read(512)
            self._warmed_at = time.time()
        except Exception as exc:  # noqa: BLE001 - direct page may still succeed
            logger.warning("Futu session warm-up failed: %s", type(exc).__name__)

    def _set_waf_cookie(self, raw_cookie: str) -> None:
        if "=" not in raw_cookie:
            raise FutuWafError("WAF cookie is malformed")
        name, value = raw_cookie.split("=", 1)
        cookie = http.cookiejar.Cookie(
            version=0,
            name=name,
            value=value,
            port=None,
            port_specified=False,
            domain=".futunn.com",
            domain_specified=True,
            domain_initial_dot=True,
            path="/",
            path_specified=True,
            secure=True,
            expires=int(time.time()) + 900,
            discard=False,
            comment=None,
            comment_url=None,
            rest={"HttpOnly": None},
            rfc2109=False,
        )
        self.cookie_jar.set_cookie(cookie)

    def _fetch_sync(self, symbol: str) -> FutuNewsResult:
        self._ensure_session()
        url = FUTU_NEWS_URL.format(symbol=symbol)
        try:
            with self.opener.open(url, timeout=self.timeout) as response:
                html = response.read().decode("utf-8", errors="ignore")
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 410):
                return FutuNewsResult("unavailable", [], f"HTTP {exc.code}")
            if exc.code in (403, 429):
                return FutuNewsResult("rate_limited", [], f"HTTP {exc.code}")
            return FutuNewsResult("error", [], f"HTTP {exc.code}: {exc.reason}")
        except Exception as exc:  # noqa: BLE001 - isolate one asset request
            return FutuNewsResult("error", [], f"{type(exc).__name__}: {exc}")

        if WAF_TOKEN_MARKER in html:
            match = re.search(r"<script>([\s\S]*?)</script>", html)
            if not match:
                return FutuNewsResult("error", [], "WAF challenge script missing")
            try:
                self._set_waf_cookie(
                    _solve_waf_challenge(match.group(1), node_binary=self.node_binary)
                )
                with self.opener.open(url, timeout=self.timeout) as response:
                    html = response.read().decode("utf-8", errors="ignore")
            except Exception as exc:  # noqa: BLE001 - classify for retry
                return FutuNewsResult("rate_limited", [], f"WAF challenge failed: {exc}")

        if any(marker in html for marker in RATE_LIMIT_MARKERS):
            return FutuNewsResult("rate_limited", [], "Futu rate limit page")

        rows = _parse_stock_page(html)
        if rows is None:
            return FutuNewsResult("error", [], "Futu initial state is missing or malformed")

        items: List[FutuNewsItem] = []
        for raw in rows:
            detail_url = str(raw.get("url") or "").strip()
            title = str(raw.get("title") or "").strip()
            if not detail_url or not title:
                continue
            epoch = normalize_epoch_seconds(raw.get("time"))
            news_id = str(raw.get("id") or raw.get("newsUniqueId") or "").strip()
            if not news_id:
                news_id = hashlib.sha256(detail_url.encode("utf-8")).hexdigest()[:24]
            content = str(raw.get("content") or raw.get("abstract") or "").strip()
            items.append(
                FutuNewsItem(
                    id=news_id,
                    url=detail_url,
                    title=title,
                    content=content,
                    source="Futu",
                    published_at=(
                        datetime.fromtimestamp(epoch, tz=timezone.utc) if epoch else None
                    ),
                )
            )
        return FutuNewsResult("success", items)

    async def fetch(self, symbol: str) -> FutuNewsResult:
        """Fetch one ticker page without blocking the broadcast event loop."""
        return await asyncio.to_thread(self._fetch_sync, symbol)


__all__ = [
    "FutuNewsClient",
    "FutuNewsItem",
    "FutuNewsResult",
    "FutuWafError",
    "normalize_epoch_seconds",
    "resolve_futu_symbol",
]
