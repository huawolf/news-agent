"""Portable daily directory logging with explicit subsystem ownership."""
from __future__ import annotations

import logging
import shutil
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from pathlib import Path


LOG_NAMES = ("app", "fetch", "push", "web", "mcp")

_quiet_fetch_cycle: ContextVar[bool] = ContextVar(
    "quiet_fetch_cycle", default=False
)

ROUTES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("src.fetcher", ("fetch",)),
    ("src.adapters", ("fetch",)),
    ("src.adapters.crypto_crawler", ("fetch",)),
    ("src.pipeline", ("fetch",)),
    ("src.orchestrator", ("fetch",)),
    ("src.dedup", ("fetch",)),
    ("src.ai_failure_guard", ("fetch",)),
    ("src.price_move_events", ("fetch",)),
    ("src.future_signals", ("fetch",)),
    ("src.futu_watchlist_news", ("fetch",)),
    ("src.futu_news_api", ("fetch",)),
    ("src.llm", ("fetch",)),
    ("src.decision", ("fetch",)),
    ("src.translation", ("fetch",)),
    ("src.master_client", ("fetch",)),
    ("src.sync_client", ("fetch",)),
    ("src.push", ("push",)),
    ("src.api", ("app", "web")),
    ("src.server", ("app", "web")),
    ("src.master_mcp", ("app", "mcp")),
    ("src.report_queue", ("mcp",)),
    ("src.report_worker", ("mcp",)),
    # Report receipts belong to the MCP processing stream and legacy callers
    # still use the old ``src.audit`` logger name.
    ("src.audit", ("mcp",)),
)

PIPELINES: tuple[tuple[str, str], ...] = (
    ("src.adapters.feed_browser", "rss_browser_fetch"),
    ("src.adapters.futu_watchlist_news", "futu_watchlist_news"),
    ("src.adapters.github_trending", "github_trending_fetch"),
    ("src.adapters.google_news", "google_news_fetch"),
    ("src.adapters.hackernews", "hackernews_fetch"),
    ("src.adapters.signals", "signal_sources_fetch"),
    ("src.adapters.crypto_crawler", "crypto_crawler_fetch"),
    ("src.adapters", "source_adapters_fetch"),
    ("src.fetcher", "rss_fetch"),
    ("src.price_move_events", "price_move_events"),
    ("src.future_signals", "future_signals"),
    ("src.futu_watchlist_news", "futu_watchlist_news"),
    ("src.futu_news_api", "futu_news_api"),
    ("src.pipeline", "fetch_pipeline"),
    ("src.orchestrator", "fetch_orchestration"),
    ("src.dedup", "dedup"),
    ("src.ai_failure_guard", "ai_failure_control"),
    ("src.llm", "llm_scoring"),
    ("src.decision", "decision"),
    ("src.translation", "translation"),
    ("src.master_client", "master_sync"),
    ("src.sync_client", "master_sync"),
    ("src.push", "push"),
    ("src.api", "web_api"),
    ("src.server", "web_api"),
    ("uvicorn", "web_api"),
    ("src.master_mcp", "mcp_api"),
    ("src.report_queue", "mcp_report_queue"),
    ("src.report_worker", "mcp_report_queue"),
    ("src.audit", "mcp_report_audit"),
)


def current_log_dir(log_root: Path) -> Path:
    path = log_root / datetime.now().strftime("%Y%m%d")
    path.mkdir(parents=True, exist_ok=True)
    return path


def cleanup_log_dirs(log_root: Path, retention_days: int = 30) -> None:
    if retention_days <= 0 or not log_root.exists():
        return
    cutoff = (datetime.now() - timedelta(days=retention_days - 1)).strftime("%Y%m%d")
    for child in log_root.iterdir():
        if child.is_dir() and child.name.isdigit() and len(child.name) == 8 and child.name < cutoff:
            shutil.rmtree(child, ignore_errors=True)


def _targets(name: str) -> tuple[str, ...]:
    for prefix, files in ROUTES:
        if name == prefix or name.startswith(prefix + "."):
            return files
    return ("app",)


def pipeline_name(name: str) -> str:
    """Return the review-friendly pipeline label for a logger name."""
    for prefix, pipeline in PIPELINES:
        if name == prefix or name.startswith(prefix + "."):
            return pipeline
    return "application"


class _PipelineFormatter(logging.Formatter):
    """Add the subsystem pipeline label without repeating it in every call."""

    def format(self, record: logging.LogRecord) -> str:
        if not getattr(record, "pipeline", ""):
            record.pipeline = pipeline_name(record.name)
        return super().format(record)


class _RouteFilter(logging.Filter):
    def __init__(self, log_name: str):
        super().__init__()
        self.log_name = log_name

    def filter(self, record: logging.LogRecord) -> bool:
        return self.log_name in _targets(record.name)


class _FetchCycleSummaryFilter(logging.Filter):
    """Collapse a normal fetch cycle to its single summary record."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not _quiet_fetch_cycle.get():
            return True
        return bool(getattr(record, "fetch_cycle_summary", False))


@contextmanager
def quiet_fetch_cycle_logging():
    """Suppress detailed records emitted by one regular fetch cycle."""
    token = _quiet_fetch_cycle.set(True)
    try:
        yield
    finally:
        _quiet_fetch_cycle.reset(token)


def configure_logging(log_dir: Path, retention_days: int = 30) -> logging.Logger:
    """Attach subsystem file handlers and a console stream exactly once."""
    root = logging.getLogger()
    configured = any(
        isinstance(filter_, _RouteFilter)
        for handler in root.handlers
        for filter_ in handler.filters
    )
    root.setLevel(logging.INFO)
    # APScheduler emits two INFO records for every trigger, including minute
    # scans that intentionally do no work. Keep warnings, misfires and failures;
    # jobs emit their own business summaries when something important happens.
    logging.getLogger("apscheduler.executors").setLevel(logging.WARNING)
    if configured:
        return logging.getLogger("news_agent")

    cleanup_log_dirs(log_dir, retention_days)
    daily_dir = current_log_dir(log_dir)
    formatter = _PipelineFormatter(
        "%(asctime)s %(levelname)-5s pid=%(process)d "
        "pipeline=%(pipeline)s %(name)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    summary_filter = _FetchCycleSummaryFilter()
    for name in LOG_NAMES:
        handler = logging.FileHandler(daily_dir / f"{name}.log", encoding="utf-8")
        handler.setFormatter(formatter)
        handler.addFilter(_RouteFilter(name))
        handler.addFilter(summary_filter)
        root.addHandler(handler)

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    console.addFilter(summary_filter)
    root.addHandler(console)
    return logging.getLogger("news_agent")
