from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from src.api.console import build_console_router, local_console_guard
from src.api.dependencies import admin_identity
from src.api.master import router as master_router
from src.api.reporters import router as reporters_router
from src.api.slaver import router as slaver_router
from src.api.ui import backoffice, portal, slaver_console, user_settings
from src.ai_failure_guard import (
    AiProcessingPausedError,
    is_future_signals_paused,
    is_processing_paused,
    reset_ai_failure_guard,
)
from src.app_logging import configure_logging
from src.config import get_mode, load_config
from src.config import get_future_signals_config
from src.config import get_futu_watchlist_news_config
from src.config import get_github_trending_schedule_config
from src.config import get_price_move_events_config
from src.db.bootstrap import bootstrap, resolve_owner
from src.db.session import dispose_engine
from src.db.session import session_scope
from src.db.repositories import get_setting
from src.config import get_server_url
from src.config import get_tokenizer_config
from src.dedup.tokenizer import configure as configure_tokenizer
from src.runtime import ensure_runtime_dirs

logger = logging.getLogger(__name__)


async def run_shared_push(session, config: dict, locale: str = "") -> dict:
    """Push the shared digest to the instance's own channels.

    The shared channels keep their instance-wide behaviour: one watchlist, one
    limit set, one history scope per channel.
    """
    from src.push.runner import push_shared_channels

    return await push_shared_channels(session, config, locale)


def _slaver_backoffice(request: Request):
    return slaver_console(request)


def create_app(config: dict | str | Path | None = None) -> FastAPI:
    if isinstance(config, dict):
        runtime_config = config
    else:
        runtime_config = load_config(str(config) if config else None)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        reset_ai_failure_guard()
        fetch_logger = logging.getLogger("src.pipeline")
        github_logger = logging.getLogger("src.pipeline")
        future_logger = logging.getLogger("src.future_signals")
        futu_logger = logging.getLogger("src.futu_watchlist_news")
        paths = ensure_runtime_dirs()
        configure_logging(
            paths["logs"],
            int((app.state.config.get("log") or {}).get("retention_days", 30)),
        )
        bootstrap(app.state.config)
        configure_logging(
            paths["logs"],
            int((app.state.config.get("log") or {}).get("retention_days", 30)),
        )
        tokenizer = get_tokenizer_config(app.state.config)
        configure_tokenizer(tokenizer["user_dict"], tokenizer["extra_stopwords"])
        scheduler = AsyncIOScheduler()
        mcp_client = None

        from src.push.runner import start_delivery_worker, stop_delivery_worker

        await start_delivery_worker()

        async def execute_fetch_cycle():
            from src.orchestrator import run_slaver_fetch_cycle
            from src.pipeline import run_fetch_cycle

            nonlocal mcp_client
            mode = get_mode(app.state.config)
            with session_scope() as session:
                owner = resolve_owner(session, app.state.config)
                if mode == "slaver" and get_server_url(app.state.config) and not owner.startswith("user:"):
                    return None
                user_id = owner.removeprefix("user:")
                if mode == "master":
                    report = await run_fetch_cycle(session, app.state.config, owner=owner, is_master=True)
                else:
                    token = get_setting(session, "manai_pic_jwt", "")
                    from src.master_client import MasterMCPClient

                    if mcp_client is None:
                        mcp_client = MasterMCPClient(app.state.config, token)
                    else:
                        await mcp_client.update_token(token)
                    report = await run_slaver_fetch_cycle(
                        session, app.state.config, owner=owner, user_id=user_id,
                        token=token, mcp_client=mcp_client,
                    )
            if mode == "master":
                await run_realtime_push(report)
            return report

        async def fetch_job() -> None:
            lock = app.state.fetch_lock
            if lock.locked():
                return
            if is_processing_paused():
                app.state.fetch_state = {
                    "status": "paused",
                    "started_at": None,
                    "report": None,
                    "message": "AI 处理已暂停，请排查 decision/LLM 后重启服务。",
                }
                return
            await lock.acquire()
            app.state.fetch_state = {
                "status": "running",
                "started_at": datetime.now(timezone.utc).isoformat(),
                "report": None,
            }
            try:
                report = await execute_fetch_cycle()
                app.state.fetch_state = {
                    "status": "completed",
                    "started_at": app.state.fetch_state["started_at"],
                    "report": report.__dict__ if report is not None else None,
                }
            except AiProcessingPausedError as exc:
                fetch_logger.warning("scheduled fetch cycle paused: %s", exc)
                app.state.fetch_state = {
                    "status": "paused",
                    "started_at": app.state.fetch_state["started_at"],
                    "report": None,
                    "message": "AI 处理已暂停，请排查 decision/LLM 后重启服务。",
                }
            except Exception:
                fetch_logger.exception("scheduled fetch cycle failed")
                app.state.fetch_state = {
                    "status": "failed",
                    "started_at": app.state.fetch_state["started_at"],
                    "report": None,
                    "message": "抓取失败，请检查本地日志。",
                }
            finally:
                lock.release()

        async def run_realtime_push(report) -> None:
            if get_mode(app.state.config) != "master" or not report or not report.inserted:
                return
            from sqlalchemy import select
            from src.db.models import Signal
            from src.push.runner import run_realtime_delivery, submit_delivery

            with session_scope() as session:
                signal_ids = list(session.scalars(select(Signal.id).where(Signal.batch_id == report.batch_id)))
            if not signal_ids:
                return

            async def job() -> None:
                with session_scope() as session:
                    await run_realtime_delivery(session, app.state.config, signal_ids=signal_ids)

            # The realtime push joins the shared delivery stream, so it waits
            # for a message already in flight instead of racing it.
            if not submit_delivery(job):
                await job()

        app.state.fetch_runner = execute_fetch_cycle

        async def push_job(locale: str = "") -> None:
            from src.push.runner import submit_delivery

            async def job() -> None:
                with session_scope() as session:
                    await run_shared_push(session, app.state.config, locale)

            if not submit_delivery(job):
                await job()

        async def user_push_job() -> None:
            """Deliver the per-user scheduled digests whose time has come.

            One job handles every user, so a user with a 09:00 slot and a user
            with a 17:00 slot are served by the same scan: the job runs every
            minute and each user is checked against their own timezone.
            """
            from src.push.runner import run_scheduled_delivery, submit_delivery
            # The slot is decided when the scan runs, not when the message
            # goes out: a queued delivery must not slide into the next slot.
            now = datetime.now(timezone.utc)

            async def job() -> None:
                with session_scope() as session:
                    await run_scheduled_delivery(session, app.state.config, now=now)

            if not submit_delivery(job):
                await job()

        async def github_trending_job() -> None:
            if get_mode(app.state.config) != "master":
                return
            if is_processing_paused():
                return
            lock = app.state.github_trending_lock
            if lock.locked():
                return
            await lock.acquire()
            try:
                from src.pipeline import run_github_trending_cycle

                with session_scope() as session:
                    report = await run_github_trending_cycle(
                        session, app.state.config
                    )
                for error in report.errors:
                    github_logger.warning("github trending scoring failed: %s", error)
            except AiProcessingPausedError as exc:
                github_logger.warning("scheduled GitHub Trending cycle paused: %s", exc)
            except Exception:  # noqa: BLE001 - preserve the service process
                github_logger.exception("scheduled GitHub Trending cycle failed")
            finally:
                lock.release()

        async def future_signals_job() -> None:
            if is_future_signals_paused():
                return
            settings = get_future_signals_config(app.state.config)
            if not settings["enabled"] or not settings["assets"]:
                return
            lock = app.state.future_signals_lock
            if lock.locked():
                return
            await lock.acquire()
            try:
                from src.future_signals import run_future_signal_cycle
                from src.push.runner import run_realtime_delivery, submit_delivery

                with session_scope() as session:
                    owner = resolve_owner(session, app.state.config)
                    report = await run_future_signal_cycle(
                        session,
                        app.state.config,
                        owner=owner,
                        is_master=get_mode(app.state.config) == "master",
                    )
                future_logger.info(
                    "future-signal cycle completed assets=%s/%s inserted=%s "
                    "duplicates=%s errors=%s",
                    report.assets_succeeded,
                    report.assets_total,
                    report.inserted,
                    report.duplicates,
                    len(report.errors),
                )
                for error in report.errors:
                    future_logger.warning("future-signal asset failed: %s", error)
                if report.inserted_ids:
                    async def job() -> None:
                        with session_scope() as session:
                            await run_realtime_delivery(
                                session,
                                app.state.config,
                                signal_ids=report.inserted_ids,
                            )

                    if not submit_delivery(job):
                        await job()
            except AiProcessingPausedError as exc:
                future_logger.warning("scheduled future-signal cycle paused: %s", exc)
            except Exception:  # noqa: BLE001 - preserve the service process
                future_logger.exception("scheduled future-signal cycle failed")
            finally:
                lock.release()

        async def futu_watchlist_news_job() -> None:
            if is_processing_paused():
                return
            settings = get_futu_watchlist_news_config(app.state.config)
            if (
                not settings["enabled"]
                or get_mode(app.state.config) != "master"
            ):
                return
            lock = app.state.futu_watchlist_news_lock
            if lock.locked():
                return
            await lock.acquire()
            try:
                report = await app.state.futu_watchlist_news_runtime.tick(
                    app.state.config,
                    is_master=True,
                )
                if report.inserted_ids:
                    from src.push.runner import run_realtime_delivery, submit_delivery

                    async def job() -> None:
                        with session_scope() as session:
                            await run_realtime_delivery(
                                session,
                                app.state.config,
                                signal_ids=report.inserted_ids,
                            )

                    if not submit_delivery(job):
                        await job()
            except AiProcessingPausedError as exc:
                futu_logger.warning("scheduled Futu watchlist-news batch paused: %s", exc)
            except Exception:  # noqa: BLE001 - preserve the service process
                futu_logger.exception("scheduled Futu watchlist-news batch failed")
            finally:
                lock.release()

        def apply_schedule() -> None:
            """(Re)build all recurring jobs from the current config.

            Called once at startup and again whenever the console saves new
            delivery settings, so an interval or push-time change takes effect
            without a restart. Each pipeline owns an explicit job id and
            trigger. The scheduler configuration therefore controls pipelines
            independently instead of coupling them to the regular fetch cycle.
            """
            if not scheduler.running:
                return
            schedule_config = app.state.config.get("schedule") or {}
            if schedule_config.get("fetch_enabled", True):
                interval = int(schedule_config.get("fetch_interval_minutes", 60))
                scheduler.add_job(
                    fetch_job,
                    "interval",
                    minutes=max(1, interval),
                    id="fetch",
                    replace_existing=True,
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=300,
                )
            else:
                fetch_job_ref = scheduler.get_job("fetch")
                if fetch_job_ref is not None:
                    fetch_job_ref.remove()

            github_schedule = get_github_trending_schedule_config(
                app.state.config
            )
            if github_schedule["enabled"] and get_mode(app.state.config) == "master":
                try:
                    github_timezone = ZoneInfo(github_schedule["timezone"])
                except Exception:
                    github_timezone = ZoneInfo("UTC")
                scheduler.add_job(
                    github_trending_job,
                    CronTrigger.from_crontab(
                        github_schedule["cron"], timezone=github_timezone
                    ),
                    id="github_trending",
                    replace_existing=True,
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=1800,
                )
            else:
                github_job_ref = scheduler.get_job("github_trending")
                if github_job_ref is not None:
                    github_job_ref.remove()
            for job in scheduler.get_jobs():
                if job.id.startswith("push:"):
                    job.remove()
            # Users may sit on their own timezone and their own times, so the
            # per-user schedule is checked every minute instead of being
            # registered as one cron job per user.
            scheduler.add_job(
                user_push_job,
                "interval",
                minutes=1,
                id="push:users",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=60,
            )
            delivery_config = app.state.config.get("delivery") or {}
            timezone_name = str(delivery_config.get("timezone") or "UTC")
            try:
                scheduler_timezone = ZoneInfo(timezone_name)
            except Exception:
                scheduler_timezone = ZoneInfo("UTC")
            for item in delivery_config.get("schedules", []):
                cron = item.get("cron") if isinstance(item, dict) else None
                if cron:
                    # A schedule may pin a locale; without one the digest is
                    # built in the main language.
                    schedule_locale = str((item or {}).get("locale") or "")
                    scheduler.add_job(
                        push_job,
                        CronTrigger.from_crontab(cron, timezone=scheduler_timezone),
                        id=f"push:{item.get('id', cron)}",
                        args=[schedule_locale],
                        replace_existing=True,
                        max_instances=1,
                        coalesce=True,
                        misfire_grace_time=300,
                    )

            future_signals = get_future_signals_config(app.state.config)
            if future_signals["enabled"] and future_signals["assets"]:
                try:
                    future_timezone = ZoneInfo(future_signals["timezone"])
                except Exception:
                    future_timezone = ZoneInfo("UTC")
                scheduler.add_job(
                    future_signals_job,
                    CronTrigger.from_crontab(
                        future_signals["cron"], timezone=future_timezone
                    ),
                    id="future_signals",
                    replace_existing=True,
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=1800,
                )
            else:
                existing_job = scheduler.get_job("future_signals")
                if existing_job is not None:
                    existing_job.remove()

            futu_watchlist_news = get_futu_watchlist_news_config(app.state.config)
            if (
                futu_watchlist_news["enabled"]
                and get_mode(app.state.config) == "master"
            ):
                scheduler.add_job(
                    futu_watchlist_news_job,
                    "interval",
                    minutes=1,
                    id="futu_watchlist_news",
                    replace_existing=True,
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=60,
                )
            else:
                existing_job = scheduler.get_job("futu_watchlist_news")
                if existing_job is not None:
                    existing_job.remove()

        app.state.apply_schedule = apply_schedule
        scheduler.start()
        apply_schedule()
        app.state.scheduler = scheduler
        price_runtime = app.state.price_move_events_runtime
        price_settings = get_price_move_events_config(app.state.config)
        if price_settings["enabled"] and get_mode(app.state.config) == "master":
            from src.push.runner import run_realtime_delivery, submit_delivery

            async def deliver_price_event(signal_ids: list[str]) -> None:
                async def job() -> None:
                    with session_scope() as session:
                        await run_realtime_delivery(
                            session,
                            app.state.config,
                            signal_ids=signal_ids,
                        )

                if not submit_delivery(job):
                    await job()

            price_runtime.start(
                app.state.config,
                on_inserted=deliver_price_event,
            )
        mcp = None
        try:
            if get_mode(app.state.config) == "master":
                from src.master_mcp import mount_master_mcp, run_session_manager

                mcp = mount_master_mcp(app, app.state.config)
                async with run_session_manager(mcp):
                    yield
            else:
                yield
        finally:
            await price_runtime.stop()
            await stop_delivery_worker()
            if mcp_client is not None:
                await mcp_client.close()
            if scheduler.running:
                scheduler.shutdown(wait=False)
            dispose_engine()

    app = FastAPI(title="News Agent", lifespan=lifespan)
    app.state.config = runtime_config
    app.state.fetch_lock = asyncio.Lock()
    app.state.future_signals_lock = asyncio.Lock()
    app.state.futu_watchlist_news_lock = asyncio.Lock()
    app.state.github_trending_lock = asyncio.Lock()
    from src.futu_watchlist_news import FutuWatchlistNewsRuntime
    from src.price_move_events import PriceMoveEventRuntime

    app.state.futu_watchlist_news_runtime = FutuWatchlistNewsRuntime()
    app.state.price_move_events_runtime = PriceMoveEventRuntime()
    app.state.fetch_state = {"status": "idle", "started_at": None, "report": None}
    app.mount(
        "/static",
        StaticFiles(directory=Path(__file__).parent / "static"),
        name="portal-static",
    )
    # The operations console (LLM / RSS sources / preferences / fetch-once) is
    # one shared implementation: master guards it with the admin JWT, slaver
    # with loopback-only access. See ``src/api/console.py``.
    console_guard = admin_identity if get_mode(runtime_config) == "master" else local_console_guard
    app.include_router(build_console_router(console_guard))
    app.include_router(reporters_router)
    if get_mode(runtime_config) == "master":
        app.include_router(master_router)
        def master_portal(request: Request):
            return portal("master", request)

        app.add_api_route("/", master_portal, methods=["GET"])
        # The signed-in user's own settings page: display name, personal
        # Feishu webhook, personal watchlist and personal push switches.
        app.add_api_route("/settings", user_settings, methods=["GET"])
    else:
        app.include_router(slaver_router)
        def slaver_portal(request: Request):
            return portal("slaver", request)

        app.add_api_route("/", slaver_portal, methods=["GET"])
    if get_mode(runtime_config) == "master":
        app.add_api_route("/backoffice", backoffice, methods=["GET"])
    else:
        app.add_api_route("/backoffice", _slaver_backoffice, methods=["GET"])
        app.add_api_route("/console", _slaver_backoffice, methods=["GET"] )
    return app
