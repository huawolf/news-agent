"""Durable MCP report queue and its independent processing worker."""

from __future__ import annotations

import asyncio
import logging
import traceback
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List

from sqlalchemy import and_, or_, select, update

from src.ai_failure_guard import AiProcessingPausedError, is_processing_paused
from src.config import get_failure_control_config, get_report_config
from src.db.models import ReportQueue
from src.db.session import is_postgres, session_scope

logger = logging.getLogger(__name__)
audit_logger = logging.getLogger("src.audit.report")


@dataclass(frozen=True)
class ReportJob:
    id: str
    queue_batch_id: str
    user_id: str
    source_url: str
    payload: Dict[str, Any]
    attempts: int


def _one_line(value: Any, limit: int = 500) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
    return text if len(text) <= limit else f"{text[:limit]}..."


def _payload_log(payload: Dict[str, Any]) -> str:
    return (
        f"url={_one_line(payload.get('url') or payload.get('link'), 2048)!r} "
        f"title={_one_line(payload.get('title'), 512)!r} "
        f"summary={_one_line(payload.get('summary'), 500)!r} "
        f"source={_one_line(payload.get('source'), 128)!r} "
        f"published={payload.get('published') or payload.get('published_at') or '-'} "
        f"assets={payload.get('assets') or []}"
    )


def _json_payload(entry: Dict[str, Any]) -> Dict[str, Any]:
    payload = dict(entry)
    published = payload.get("published")
    if isinstance(published, datetime):
        payload["published"] = published.astimezone(timezone.utc).isoformat()
    return payload


def enqueue_report_entries(
    user_id: str,
    entries: Iterable[Dict[str, Any]],
    *,
    queue_batch_id: str = "",
) -> List[str]:
    """Persist validated entries and return their queue identifiers."""
    now = datetime.now(timezone.utc)
    batch_id = queue_batch_id or (
        f"{now.strftime('%Y%m%dT%H%M%S.%fZ')}-{uuid.uuid4().hex}"
    )
    rows: List[ReportQueue] = []
    for entry in entries:
        entry_id = uuid.uuid4().hex
        rows.append(
            ReportQueue(
                id=entry_id,
                user_id=str(user_id),
                queue_batch_id=batch_id,
                source_url=str(entry.get("url") or entry.get("link") or ""),
                payload=_json_payload(entry),
                status="pending",
                attempts=0,
                available_at=now,
                last_error="",
                result={},
                created_at=now,
                updated_at=now,
            )
        )
    if rows:
        with session_scope() as session:
            session.add_all(rows)
    return [row.id for row in rows]


def _claimable(now: datetime):
    return or_(
        and_(ReportQueue.status == "pending", ReportQueue.available_at <= now),
        and_(
            ReportQueue.status == "processing",
            ReportQueue.lease_until.is_not(None),
            ReportQueue.lease_until <= now,
        ),
    )


def claim_report_jobs(limit: int, lease_seconds: int) -> List[ReportJob]:
    """Claim up to ``limit`` rows, recovering expired worker leases."""
    now = datetime.now(timezone.utc)
    lease_until = now + timedelta(seconds=lease_seconds)
    claimed: List[ReportJob] = []
    with session_scope() as session:
        statement = (
            select(ReportQueue)
            .where(_claimable(now))
            .order_by(ReportQueue.available_at.asc(), ReportQueue.created_at.asc())
            .limit(limit)
        )
        if is_postgres():
            statement = statement.with_for_update(skip_locked=True)
        rows = list(session.scalars(statement))
        for row in rows:
            next_attempt = int(row.attempts or 0) + 1
            result = session.execute(
                update(ReportQueue)
                .where(ReportQueue.id == row.id, _claimable(now))
                .values(
                    status="processing",
                    attempts=ReportQueue.attempts + 1,
                    locked_at=now,
                    lease_until=lease_until,
                    updated_at=now,
                )
            )
            if result.rowcount != 1:
                continue
            claimed.append(
                ReportJob(
                    id=row.id,
                    queue_batch_id=row.queue_batch_id,
                    user_id=row.user_id,
                    source_url=row.source_url,
                    payload=dict(row.payload or {}),
                    attempts=next_attempt,
                )
            )
    return claimed


def complete_report_job(job_id: str, result: Dict[str, Any]) -> None:
    now = datetime.now(timezone.utc)
    with session_scope() as session:
        session.execute(
            update(ReportQueue)
            .where(ReportQueue.id == job_id)
            .values(
                status="completed",
                last_error="",
                result=result,
                locked_at=None,
                lease_until=None,
                completed_at=now,
                updated_at=now,
            )
        )


def fail_report_job(job: ReportJob, error: str, config: Dict[str, Any]) -> Dict[str, Any]:
    """Schedule a retry, or mark the row failed after the attempt limit."""
    report = get_report_config(config)
    now = datetime.now(timezone.utc)
    terminal = job.attempts >= report["queue_max_attempts"]
    delay = min(
        3600,
        report["queue_retry_base_seconds"] * (2 ** max(0, job.attempts - 1)),
    )
    values = {
        "status": "failed" if terminal else "pending",
        "last_error": error[:16000],
        "result": {
            "outcome": "failed" if terminal else "retry_scheduled",
            "attempt": job.attempts,
            "error": error.splitlines()[0] if error else "",
            "available_at": (
                None
                if terminal
                else (now + timedelta(seconds=delay)).isoformat()
            ),
        },
        "locked_at": None,
        "lease_until": None,
        "updated_at": now,
    }
    if not terminal:
        values["available_at"] = now + timedelta(seconds=delay)
    with session_scope() as session:
        session.execute(update(ReportQueue).where(ReportQueue.id == job.id).values(**values))
    return {
        "status": str(values["status"]),
        "available_at": values.get("available_at"),
        "result": values["result"],
    }


def pause_report_job(
    job: ReportJob, error: str, config: Dict[str, Any]
) -> Dict[str, Any]:
    """Return the current job to the queue while AI processing is paused.

    The nine failed API attempts already produced the alert and pause. They
    must not consume the separate report-queue attempt budget as well.
    """
    policy = get_failure_control_config(config)
    now = datetime.now(timezone.utc)
    available_at = now + timedelta(
        seconds=max(0, int(policy["retry_delay_seconds"]))
    )
    result = {
        "outcome": "retry_scheduled",
        "attempt": max(0, job.attempts - 1),
        "reason": "ai_processing_paused",
        "error": error.splitlines()[0] if error else "",
        "available_at": available_at.isoformat(),
    }
    with session_scope() as session:
        session.execute(
            update(ReportQueue)
            .where(ReportQueue.id == job.id)
            .values(
                status="pending",
                attempts=max(0, job.attempts - 1),
                available_at=available_at,
                last_error=error[:16000],
                result=result,
                locked_at=None,
                lease_until=None,
                updated_at=now,
            )
        )
    return {
        "status": "pending",
        "available_at": available_at,
        "result": result,
    }


async def process_available_reports(
    config: Dict[str, Any], limit: int | None = None
) -> List[Dict[str, Any]]:
    """Process one bounded queue claim sequentially and isolate row failures.

    Claiming, processing and completion keep separate transaction boundaries.
    The processing function itself opens only short transactions around its
    database reads and writes, never around LLM calls.
    """
    from src.master_mcp import process_report_entry

    if is_processing_paused():
        return []

    report = get_report_config(config)
    jobs = claim_report_jobs(
        limit or report["queue_batch_size"], report["queue_lease_seconds"]
    )
    results: List[Dict[str, Any]] = []
    for job in jobs:
        logger.info(
            "report queue claimed id=%s queue_batch_id=%s user=%s attempts=%d %s",
            job.id,
            job.queue_batch_id,
            job.user_id,
            job.attempts,
            _payload_log(job.payload),
        )
        try:
            result = await process_report_entry(config, job.user_id, job.payload)
            completed_at = datetime.now(timezone.utc).isoformat()
            result = {
                **result,
                "queue_id": job.id,
                "queue_batch_id": job.queue_batch_id,
                "user_id": job.user_id,
                "attempts": job.attempts,
                "completed_at": completed_at,
            }
            complete_report_job(job.id, result)
            results.append({"id": job.id, "status": "completed", **result})
            item = result.get("item") or job.payload
            signal_ids = result.get("signal_ids") or result.get("inserted_ids") or []
            logger.info(
                "report queue completed id=%s outcome=%s queue_batch_id=%s "
                "user=%s attempts=%d direction=%s score=%s final_score=%s "
                "signal_ids=%s inserted=%d hidden=%d duplicates=%d rejected=%d "
                "reason=%r %s",
                job.id,
                result.get("outcome"),
                job.queue_batch_id,
                job.user_id,
                job.attempts,
                result.get("direction"),
                result.get("score"),
                result.get("final_score"),
                signal_ids,
                int(result.get("inserted", 0)),
                int(result.get("hidden", 0)),
                int(result.get("duplicates", 0)),
                len(result.get("rejected") or []),
                result.get("reason") or "",
                _payload_log(item),
            )
            audit_logger.info(
                "report completed queue_id=%s outcome=%s user=%s direction=%s "
                "score=%s final_score=%s signal_ids=%s duplicates=%d rejected=%d %s",
                job.id,
                result.get("outcome"),
                job.user_id,
                result.get("direction"),
                result.get("score"),
                result.get("final_score"),
                signal_ids,
                int(result.get("duplicates", 0)),
                len(result.get("rejected") or []),
                _payload_log(item),
            )
            for rejection in result.get("rejected") or []:
                audit_logger.warning(
                    "report rejected queue_id=%s user=%s index=%s url=%r reason=%s",
                    job.id,
                    job.user_id,
                    rejection.get("index"),
                    rejection.get("url"),
                    rejection.get("reason"),
                )
        except asyncio.CancelledError:
            raise
        except AiProcessingPausedError as exc:
            error_trace = (
                f"{type(exc).__name__}: {exc}\n\n{traceback.format_exc()}"
            )
            failure = pause_report_job(job, error_trace, config)
            results.append(
                {
                    "id": job.id,
                    "status": failure["status"],
                    "error": str(exc),
                    "available_at": failure["available_at"].isoformat(),
                }
            )
            logger.warning(
                "report queue paused id=%s queue_batch_id=%s user=%s "
                "retry_at=%s reason=%r %s",
                job.id,
                job.queue_batch_id,
                job.user_id,
                failure["available_at"].isoformat(),
                str(exc),
                _payload_log(job.payload),
            )
            audit_logger.warning(
                "report paused queue_id=%s user=%s reason=%r %s",
                job.id,
                job.user_id,
                str(exc),
                _payload_log(job.payload),
            )
            break
        except Exception as exc:  # noqa: BLE001 - one row must not stop the worker
            error_trace = (
                f"{type(exc).__name__}: {exc}\n\n{traceback.format_exc()}"
            )
            failure = fail_report_job(job, error_trace, config)
            results.append(
                {
                    "id": job.id,
                    "status": failure["status"],
                    "error": str(exc),
                    "available_at": (
                        failure["available_at"].isoformat()
                        if failure["available_at"]
                        else None
                    ),
                }
            )
            logger.exception(
                "report queue failed id=%s queue_batch_id=%s user=%s attempts=%d "
                "status=%s retry_at=%s %s",
                job.id,
                job.queue_batch_id,
                job.user_id,
                job.attempts,
                failure["status"],
                (
                    failure["available_at"].isoformat()
                    if failure["available_at"]
                    else "-"
                ),
                _payload_log(job.payload),
            )
            audit_logger.error(
                "report failed queue_id=%s status=%s user=%s attempts=%d "
                "retry_at=%s error_type=%s error=%r %s",
                job.id,
                failure["status"],
                job.user_id,
                job.attempts,
                (
                    failure["available_at"].isoformat()
                    if failure["available_at"]
                    else "-"
                ),
                type(exc).__name__,
                _one_line(exc, 1000),
                _payload_log(job.payload),
            )
    return results


async def run_report_worker(config: Dict[str, Any]) -> None:
    """Poll the queue until the service receives SIGINT or SIGTERM."""
    from src.push.runner import start_delivery_worker, stop_delivery_worker

    report = get_report_config(config)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signal_name in ("SIGINT", "SIGTERM"):
        try:
            import signal

            loop.add_signal_handler(getattr(signal, signal_name), stop.set)
        except (AttributeError, NotImplementedError, RuntimeError):
            pass

    await start_delivery_worker()
    logger.info(
        "report worker started poll_seconds=%.2f batch_size=%d",
        report["queue_poll_seconds"],
        report["queue_batch_size"],
    )
    try:
        while not stop.is_set():
            try:
                processed = await process_available_reports(config)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("report worker poll failed")
                processed = []
            if processed:
                continue
            try:
                await asyncio.wait_for(
                    stop.wait(), timeout=report["queue_poll_seconds"]
                )
            except asyncio.TimeoutError:
                pass
    finally:
        await stop_delivery_worker()
        logger.info("report worker stopped")
