"""Fetch ticker-specific Futu news from the stock news page.

Provides recent US and Hong Kong equity news, WAF handling, a short-lived
in-memory cache, and prompt context formatting.
"""

import json
import os
import re
import shutil
import subprocess
import time
import http.cookiejar
import urllib.request
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Dict, Optional

try:
    from utils import trading_lark_alarm
except Exception:
    def trading_lark_alarm(header: str, reason: str):
        pass

logger = logging.getLogger("FutuNewsAPI")

# Process-local cache: normalized symbol -> {"timestamp": float, "news": list}.
_NEWS_CACHE: Dict[str, dict] = {}
_CACHE_TTL_SECONDS = 180

# Persistent session cookie jar and opener for WAF cookies.
_COOKIE_JAR = http.cookiejar.CookieJar()
_SESSION_OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_COOKIE_JAR))
_SESSION_OPENER.addheaders = [
    ("User-Agent", "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
    ("Accept-Language", "zh-CN,zh;q=0.9"),
    ("Referer", "https://www.futunn.com/")
]
_LAST_SESSION_WARMUP: float = 0
_SESSION_WARMUP_TTL = 1800

# Alarm debounce state: symbol -> last alarm timestamp.
_ALARM_DEBOUNCE_MAP: Dict[str, float] = {}
_ALARM_DEBOUNCE_SECONDS = 300


def _send_failure_alarm(stock_symbol: str, err_msg: str):
    """Log a failure and send a debounced trading alert when available."""
    logger.error(f"❌ [FutuNewsAPI] 抓取标的 {stock_symbol} 资讯失败: {err_msg}")
    
    now = time.time()
    last_alarm = _ALARM_DEBOUNCE_MAP.get(stock_symbol, 0)
    if now - last_alarm < _ALARM_DEBOUNCE_SECONDS:
        return

    _ALARM_DEBOUNCE_MAP[stock_symbol] = now
    now_utc_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    header = f"🚨 [FutuNewsAPI] 富途资讯抓取失败报警 ({stock_symbol})"
    reason = (
        f"标的代码: {stock_symbol}\n"
        f"失败原因: {err_msg}\n"
        f"报警时间 (UTC): {now_utc_str}\n"
        f"容灾处置: 已按降级策略返回空数据放行，未中断策略主流程，请检查网络或富途WAF状态。"
    )
    try:
        trading_lark_alarm(header, reason)
    except Exception as e:
        logger.error(f"[FutuNewsAPI] 发送飞书报警失败: {e}")


def _ensure_session_warmed_up():
    """Warm up the Futu session so direct stock-page requests get a device cookie."""
    global _LAST_SESSION_WARMUP
    now = time.time()
    if now - _LAST_SESSION_WARMUP < _SESSION_WARMUP_TTL and any(c.name == 'cipher_device_id' for c in _COOKIE_JAR):
        return

    try:
        with _SESSION_OPENER.open("https://www.futunn.com/", timeout=8) as resp:
            resp.read(512)
        _LAST_SESSION_WARMUP = now
        logger.debug("[FutuNewsAPI] 成功预热富途主页 Session Cookie")
    except Exception as e:
        logger.warning(f"[FutuNewsAPI] 预热富途主页 Session 异常: {e}")


def _find_node_binary() -> str:
    """Find Node.js on PATH, in nvm directories, or at common system paths."""
    node_bin = shutil.which("node")
    if node_bin:
        return node_bin
    try:
        home = Path.home()
        nvm_nodes = sorted(home.glob(".nvm/versions/node/*/bin/node"))
        if nvm_nodes:
            return str(nvm_nodes[-1])
    except Exception:
        pass
    for p in ["/usr/local/bin/node", "/usr/bin/node", "/opt/homebrew/bin/node"]:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return "node"


def _solve_waf_challenge(script_code: str) -> Optional[str]:
    """Run the Futu WAF challenge in Node.js to obtain a wafToken cookie."""
    clean_code = re.sub(r'^\s*try\s*\{', '', script_code)
    clean_code = re.sub(r'\}\s*catch\s*\(e\)\s*\{[\s\S]*\}\s*$', '', clean_code)

    node_runner = f"""
    let capturedCookie = "";
    global.window = global;
    global.document = {{ set cookie(val) {{ capturedCookie = val; }}, get cookie() {{ return capturedCookie; }} }};
    global.sessionStorage = {{ getItem: () => null, setItem: () => {{}} }};
    window.location = {{ reload: () => {{}} }};

    try {{
        {clean_code}
        console.log("WAF_COOKIE:" + capturedCookie);
    }} catch(e) {{
        console.error(e);
    }}
    """
    node_cmd = _find_node_binary()
    try:
        proc = subprocess.run([node_cmd], input=node_runner, capture_output=True, text=True, timeout=5)
        for line in proc.stdout.splitlines():
            if line.startswith("WAF_COOKIE:"):
                return line.replace("WAF_COOKIE:", "").strip()
    except Exception as e:
        logger.warning(f"[FutuNewsAPI] Node.js ({node_cmd}) 解算 WAF Token 失败: {e}")
    return None


FUTU_SYMBOL_MAP = {
    # Hong Kong equities and listed leveraged products.
    "HK0700": "00700-HK",
    "TENCENT": "00700-HK",
    "HK1810": "01810-HK",
    "HK0992": "00992-HK",
    "HK0625": "00625-HK",
    "POPMART": "09992-HK",
    "MEITUAN": "03690-HK",
    "KUAISHOU": "01024-HK",
    "BYD": "01211-HK",
    "CSOPSAMSUNG2L": "07747-HK",
    "CSOPSKHYNIX2L": "07709-HK",
    "MINIMAX": "00100-HK",
    "ZHIPU": "02513-HK",
    "GIGADEV": "03986-HK",
    "ZHONGJI": "03308-HK",
    # Core US symbols.
    "SPCX": "SPCX-US",           # SpaceX
}


def normalize_stock_symbol(symbol: str) -> str:
    """Normalize a symbol to Futu's US (XXXX-US) or HK (XXXXX-HK) form."""
    clean_sym = symbol.strip().upper().replace("USDT", "")
    if "/" in clean_sym:
        clean_sym = clean_sym.split("/")[0]

    # 1. Prefer explicit aliases for equities and ETFs.
    if clean_sym in FUTU_SYMBOL_MAP:
        return FUTU_SYMBOL_MAP[clean_sym]

    # 2. Convert native Hong Kong codes such as HK1810 -> 01810-HK.
    if clean_sym.startswith("HK") and clean_sym[2:].isdigit():
        return f"{clean_sym[2:].zfill(5)}-HK"

    # 3. Preserve symbols that already have a supported market suffix.
    if clean_sym.endswith("-US") or clean_sym.endswith("-HK") or clean_sym.endswith("-CN"):
        return clean_sym

    # 4. Default bare symbols to the US market.
    return f"{clean_sym}-US"

def normalize_us_symbol(symbol: str) -> str:
    """Backward-compatible alias for US symbol normalization."""
    return normalize_stock_symbol(symbol)


def _normalize_epoch_seconds(value) -> Optional[int]:
    """Normalize Futu epoch values from seconds, milliseconds or microseconds."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not (number > 0):
        return None
    if number >= 1e15:
        number /= 1_000_000.0
    elif number >= 1e12:
        number /= 1_000.0
    if not (946684800 <= number <= 4102444800):
        return None
    return int(number)


def _utc_time_text(epoch_seconds: Optional[int]) -> str:
    if epoch_seconds is None:
        return ""
    return datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def get_stock_top_news(stock_symbol: str, top_n: int = 20) -> List[Dict]:
    """Return the latest ticker-specific news for a US or Hong Kong symbol.

    The source page supplies time, title, optional abstract, source, and URL.
    """
    norm_sym = normalize_stock_symbol(stock_symbol)
    if not norm_sym:
        return []

    now = time.time()

    # 1. Return a recent cached result when available.
    if norm_sym in _NEWS_CACHE:
        cache_entry = _NEWS_CACHE[norm_sym]
        if now - cache_entry["timestamp"] < _CACHE_TTL_SECONDS:
            return cache_entry["news"][:top_n]

    url = f"https://www.futunn.com/stock/{norm_sym}/news"

    try:
        # Establish the session before requesting the stock page.
        _ensure_session_warmed_up()

        with _SESSION_OPENER.open(url, timeout=10) as resp:
            html = resp.read().decode('utf-8', errors='ignore')

        # 2. Solve the WAF challenge when the page returns one.
        if "wafToken" in html:
            logger.info(f"[FutuNewsAPI] 检测到 WAF challenge，启动 Node.js 动态解算: {norm_sym}")
            m = re.search(r'<script>([\s\S]*?)</script>', html)
            if m:
                waf_cookie = _solve_waf_challenge(m.group(1))
                if waf_cookie and "=" in waf_cookie:
                    k, v = waf_cookie.split("=", 1)
                    ck = http.cookiejar.Cookie(
                        version=0, name=k, value=v, port=None, port_specified=False,
                        domain=".futunn.com", domain_specified=True, domain_initial_dot=True,
                        path="/", path_specified=True, secure=False, expires=int(time.time()) + 900,
                        discard=False, comment=None, comment_url=None, rest={'HttpOnly': None}, rfc2109=False
                    )
                    _COOKIE_JAR.set_cookie(ck)
                    with _SESSION_OPENER.open(url, timeout=10) as resp2:
                        html = resp2.read().decode('utf-8', errors='ignore')

        # 3. Back off briefly and retry once when Futu reports rate limiting.
        if "Page403" in html or "访问频繁" in html:
            logger.warning(f"[FutuNewsAPI] 遭遇富途短时频控页面(Page403)，休眠 1.2 秒后重试: {norm_sym}")
            time.sleep(1.2)
            with _SESSION_OPENER.open(url, timeout=10) as resp3:
                html = resp3.read().decode('utf-8', errors='ignore')

        start = html.find('window.__INITIAL_STATE__=')
        if start == -1:
            if "Page403" in html or "访问频繁" in html:
                err_msg = "触发富途 403 短时频控 (访问频繁，请稍后重试)"
            elif "wafToken" in html:
                err_msg = "被富途腾讯云 WAF 阻断 (WAF 动态挑战解算未通过)"
            else:
                err_msg = "未在富途页面中找到 __INITIAL_STATE__ 数据 (可能页面结构变动)"
            _send_failure_alarm(norm_sym, err_msg)
            return []

        end = html.find(';(function()', start)
        json_str = html[start + len('window.__INITIAL_STATE__='):end]
        data = json.loads(json_str)

        raw_list = data.get('stock_news', {}).get('list', [])
        formatted_list = []
        for item in raw_list:
            t_sec = _normalize_epoch_seconds(item.get('time', 0))
            time_str = _utc_time_text(t_sec)
            title = item.get('title', '').strip()
            abstract = item.get('abstract', '').strip()
            source = item.get('source', '').strip() or '富途资讯'
            detail_url = item.get('url', '').strip()

            news_item = {
                "time": time_str,
                "timestamp": t_sec or 0,
                "title": title,
                "source": source,
                "url": detail_url
            }
            if abstract:
                news_item["abstract"] = abstract

            formatted_list.append(news_item)

        # Cache the successful page response.
        _NEWS_CACHE[norm_sym] = {
            "timestamp": now,
            "news": formatted_list
        }
        return formatted_list[:top_n]

    except Exception as e:
        err_msg = f"HTTP 请求或数据解析异常: {type(e).__name__} - {e}"
        _send_failure_alarm(norm_sym, err_msg)
        return []


def get_stock_top_news_json(stock_symbol: str, top_n: int = 20) -> str:
    """Return ticker news as a formatted JSON string."""
    news = get_stock_top_news(stock_symbol, top_n=top_n)
    return json.dumps(news, ensure_ascii=False, indent=2)


def get_stock_top_news_titles_one_line(stock_symbol: str, top_n: int = 20) -> str:
    """Return ticker news titles as one pipe-separated line."""
    news_list = get_stock_top_news(stock_symbol, top_n=top_n)
    if not news_list:
        return ""
    titles = [item.get("title", "").strip() for item in news_list if item.get("title")]
    if not titles:
        return ""
    return " | ".join(f"[{i+1}] {t}" for i, t in enumerate(titles[:top_n]))


def get_stock_news_prompt_context(stock_symbol: str, top_n: int = 10, max_char_limit: int = 1500) -> str:
    """Format ticker news as bounded prompt context, or return an empty string."""
    news_list = get_stock_top_news(stock_symbol, top_n=top_n)
    if not news_list:
        return ""

    lines = ["\n\n【已获取该股票部分相关新闻（如下)，一起结合起来判断。"]
    total_len = 0

    for i, item in enumerate(news_list, 1):
        time_str = item.get("time", "")
        source = item.get("source", "")
        title = item.get("title", "")
        abstract = item.get("abstract", "")

        entry = f"{i}. [{time_str}] ({source}) {title}"
        if abstract:
            # Truncate abstracts to keep the prompt within its budget.
            short_abs = abstract[:150] + ("..." if len(abstract) > 150 else "")
            entry += f"\n   摘要: {short_abs}"

        if total_len + len(entry) > max_char_limit:
            break

        lines.append(entry)
        total_len += len(entry)

    lines.append("】")
    return "\n".join(lines)


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    test_symbol = "INTC"
    print(f"=== 测试获取 {test_symbol} Top 20 新闻 JSON ===")
    json_result = get_stock_top_news_json(test_symbol, top_n=5)
    print(json_result)

    print("\n=== 测试生成 Prompt 上下文 ===")
    prompt_ctx = get_stock_news_prompt_context(test_symbol, top_n=5)
    print(prompt_ctx)
