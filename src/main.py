from __future__ import annotations

import argparse
import asyncio
import sys
from urllib.parse import urlparse

from src.app_logging import configure_logging
from src.config import (
    get_database_url,
    get_mode,
    get_schema,
    get_server_url,
    load_config,
    redact_database_url,
)
from src.db.bootstrap import bootstrap, current_revision
from src.db.repositories import get_setting
from src.db.session import get_engine, session_scope
from src.push.digest import push_digest
from src.server import run_server
from src.runtime import ensure_runtime_dirs


def _owner(config: dict) -> str:
    if get_mode(config) == "master":
        return "public"
    if not get_server_url(config):
        return str(config.get("owner") or "pending")
    owner = str(config.get("owner") or "")
    if not owner.startswith("public") and not owner.startswith("user:"):
        raise RuntimeError("slaver requires a verified manai-pic identity before fetching")
    return owner


async def run_fetch(config: dict) -> None:
    from src.orchestrator import run_slaver_fetch_cycle
    from src.pipeline import run_fetch_cycle

    with session_scope() as session:
        owner = _owner(config)
        if get_mode(config) == "master":
            report = await run_fetch_cycle(session, config, owner=owner, is_master=True)
        else:
            token = get_setting(session, "manai_pic_jwt", "")
            report = await run_slaver_fetch_cycle(session, config, owner=owner, user_id=owner.removeprefix("user:"), token=token)
    print(report)


async def run_push(config: dict) -> None:
    with session_scope() as session:
        print(await push_digest(session, config))


SERVICE_ACTIONS = (
    "install",
    "uninstall",
    "start",
    "stop",
    "restart",
    "status",
    "health",
)


def _safe_error(exc: Exception, database_url: str) -> str:
    """An error message that cannot leak the database password."""
    message = str(exc)
    redacted = redact_database_url(database_url)
    for secret in (database_url, redacted):
        if secret:
            message = message.replace(secret, redacted)
    password = urlparse(database_url).password
    if password:
        message = message.replace(password, "***")
    return f"{type(exc).__name__}: {message}"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="news-agent")
    parser.add_argument(
        "command",
        choices=("serve", "worker", "fetch", "push", "check", "migrate", "service"),
    )
    # Only meaningful for ``service``; installers manage both the web and
    # worker units through ``service install`` and ``service restart``.
    parser.add_argument("action", nargs="?", choices=SERVICE_ACTIONS)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=12301, type=int)
    parser.add_argument("--config", default=None)
    args = parser.parse_args(argv)
    if args.command == "service" and not args.action:
        parser.error("service requires an action: " + ", ".join(SERVICE_ACTIONS))
    return args


def main() -> int:
    args = parse_args()
    if args.command == "service":
        from src import lifecycle

        print(getattr(lifecycle, args.action)())
        return 0
    config = load_config(args.config)
    paths = ensure_runtime_dirs()
    configure_logging(
        paths["logs"], int((config.get("log") or {}).get("retention_days", 30))
    )
    if args.command == "serve":
        run_server(args.host, args.port, args.config)
    elif args.command == "migrate":
        # One command that brings any supported database to the current
        # schema: migrations first, then the backend indexes and the seed.
        database_url = get_database_url(config)
        try:
            stats = bootstrap(config)
        except Exception as exc:  # noqa: BLE001 - report, do not traceback
            print(
                {
                    "migrated": False,
                    "database": redact_database_url(database_url),
                    "schema": get_schema(config),
                    "error": _safe_error(exc, database_url),
                    "hint": (
                        "Check that the database server is reachable, the database "
                        "exists, and the credentials in config.json or "
                        "NEWS_AGENT_DATABASE_URL can create tables."
                    ),
                },
                file=sys.stderr,
            )
            return 1
        engine = get_engine(get_database_url(config), get_schema(config))
        print(
            {
                "migrated": True,
                "database": redact_database_url(get_database_url(config)),
                "schema": get_schema(config),
                "revision": current_revision(engine),
                "seed": stats,
            }
        )
    elif args.command == "fetch":
        bootstrap(config)
        configure_logging(
            paths["logs"], int((config.get("log") or {}).get("retention_days", 30))
        )
        asyncio.run(run_fetch(config))
    elif args.command == "push":
        bootstrap(config)
        configure_logging(
            paths["logs"], int((config.get("log") or {}).get("retention_days", 30))
        )
        asyncio.run(run_push(config))
    elif args.command == "worker":
        bootstrap(config)
        configure_logging(
            paths["logs"], int((config.get("log") or {}).get("retention_days", 30))
        )
        from src.report_queue import run_report_worker

        try:
            asyncio.run(run_report_worker(config))
        except KeyboardInterrupt:
            pass
    else:
        print(
            {
                "mode": get_mode(config),
                "database": redact_database_url(get_database_url(config)),
                "schema": get_schema(config),
            }
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
