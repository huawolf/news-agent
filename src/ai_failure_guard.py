"""Retry and circuit-breaker policies for AI-backed processing stages."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional, TypeVar

from src.config import get_failure_control_config
from src.push.feishu import FeishuPlatform
from src.runtime import user_data_dir

logger = logging.getLogger(__name__)

T = TypeVar("T")


@dataclass(frozen=True)
class AiFailureState:
    """Failure streak state, with pause visibility shared across local processes."""

    consecutive_failures: int = 0
    alerts_triggered: int = 0
    paused: bool = False
    pause_reason: str = ""
    shared_applied: bool = False


class AiProcessingPausedError(RuntimeError):
    """Raised after the retry policy trips the processing circuit breaker."""

    def __init__(self, message: str, *, state: AiFailureState):
        super().__init__(message)
        self.state = state


class _FailureController:
    """Independent retry and pause state for one AI processing boundary."""

    def __init__(
        self,
        *,
        name: str,
        subject: str,
        pause_label: str,
        marker_filename: str,
    ) -> None:
        self.name = name
        self.subject = subject
        self.pause_label = pause_label
        self.marker_filename = marker_filename
        self.state = AiFailureState()

    @property
    def pause_path(self) -> Path:
        return user_data_dir() / "data" / self.marker_filename

    def sync_from_shared(self) -> bool:
        """Load a cross-process pause marker, or resume once it is cleared."""
        shared = _read_shared_pause(self.pause_path)
        if shared is not None:
            if not self.state.paused or not self.state.shared_applied:
                self.state = AiFailureState(
                    consecutive_failures=int(shared.get("consecutive_failures") or 0),
                    alerts_triggered=int(shared.get("alerts_triggered") or 0),
                    paused=True,
                    pause_reason=str(shared.get("pause_reason") or "shared pause"),
                    shared_applied=True,
                )
            return True
        if self.state.paused and self.state.shared_applied:
            logger.info(
                "ai processing resumed after shared pause marker was cleared "
                "control=%s previous_failures=%d previous_alerts=%d",
                self.name,
                self.state.consecutive_failures,
                self.state.alerts_triggered,
                extra={"pipeline": f"{self.name}_ai_control"},
            )
            self.state = AiFailureState()
        return self.state.paused

    def reset(self) -> None:
        _clear_shared_pause(self.pause_path)
        self.state = AiFailureState()


def get_ai_failure_state() -> AiFailureState:
    """Return the current process-wide failure state."""
    is_processing_paused()
    return _processing_controller.state


def get_future_signals_failure_state() -> AiFailureState:
    """Return the independent Grok future-signal failure state."""
    is_future_signals_paused()
    return _future_signals_controller.state


def is_processing_paused() -> bool:
    """Return whether this or another local service process paused processing."""
    return _processing_controller.sync_from_shared()


def is_future_signals_paused() -> bool:
    """Return whether Grok future-signal processing is paused."""
    return _future_signals_controller.sync_from_shared()


def reset_ai_failure_guard() -> None:
    """Reset every AI circuit breaker. Production calls this on restart."""
    _processing_controller.reset()
    _future_signals_controller.reset()


def reset_future_signals_failure_guard() -> None:
    """Reset only the independent Grok future-signal circuit breaker."""
    _future_signals_controller.reset()


def assert_processing_available(component: str) -> None:
    """Fail fast when an earlier outage tripped the processing guard."""
    if not is_processing_paused():
        return
    state = _processing_controller.state
    raise AiProcessingPausedError(
        f"AI processing is paused for component={component}: {state.pause_reason}",
        state=state,
    )


def assert_future_signals_available(component: str) -> None:
    """Fail fast when Grok future-signal processing is paused."""
    if not is_future_signals_paused():
        return
    state = _future_signals_controller.state
    raise AiProcessingPausedError(
        f"future_signals is paused for component={component}: {state.pause_reason}",
        state=state,
    )


def _utc_text() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _shared_pause_path() -> Path:
    return user_data_dir() / "data" / "ai-processing-paused.json"


def _read_shared_pause(path: Path) -> Optional[Dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as error:
        logger.warning(
            "unable to read shared AI pause state path=%s error_type=%s error=%r",
            path,
            type(error).__name__,
            _one_line(error),
        )
        return None
    return payload if isinstance(payload, dict) and payload.get("paused") else None


def _write_shared_pause(path: Path, state: AiFailureState) -> bool:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    payload = {
        "paused": True,
        "consecutive_failures": state.consecutive_failures,
        "alerts_triggered": state.alerts_triggered,
        "pause_reason": state.pause_reason,
        "paused_at": _utc_text(),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    except OSError as error:
        logger.error(
            "unable to persist shared AI pause state path=%s error_type=%s error=%r",
            path,
            type(error).__name__,
            _one_line(error),
            extra={"pipeline": "ai_failure_control"},
        )
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    return True


def _clear_shared_pause(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.error(
            "unable to clear shared AI pause state",
            extra={"pipeline": "ai_failure_control"},
        )


_processing_controller = _FailureController(
    name="processing",
    subject="AI processing",
    pause_label="处理",
    marker_filename="ai-processing-paused.json",
)
_future_signals_controller = _FailureController(
    name="future_signals",
    subject="future_signals",
    pause_label="future_signals 后续抓取",
    marker_filename="future-signals-paused.json",
)


def _resolve_policy(config: Dict[str, Any]) -> Dict[str, Any]:
    """Accept a normalized policy, its raw section, or a full app config."""
    normalized = {
        "retry_delay_seconds",
        "alert_after_failures",
        "pause_after_alerts",
        "lark_enabled",
    }
    if normalized <= set(config):
        return dict(config)
    raw_keys = {"retry_delay_seconds", "alert_after_failures", "pause_after_alerts"}
    if raw_keys.intersection(config):
        return get_failure_control_config({"failure_control": config})
    return get_failure_control_config(config)


def _context_text(context: Optional[Dict[str, Any]]) -> str:
    if not context:
        return "{}"
    return json.dumps(context, ensure_ascii=False, default=str)


def _one_line(value: object, limit: int = 1200) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else f"{text[:limit]}..."


def _alert_content(
    *,
    stage: str,
    operation: str,
    failure_count: int,
    alert_number: int,
    alert_every: int,
    pause_after_alerts: int,
    retry_delay: int,
    error: BaseException,
    context: Optional[Dict[str, Any]],
    paused: bool,
    pause_label: str,
) -> str:
    pause_at = alert_every * pause_after_alerts
    lines = [
        f"- 阶段：`{stage}`",
        f"- 操作：`{operation}`",
        f"- 连续失败：{failure_count}/{pause_at}",
        f"- 本次报警：{alert_number}/{pause_after_alerts}",
        f"- 错误：`{type(error).__name__}: {_one_line(error, 1200)}`",
        f"- 时间：`{_utc_text()}`",
        f"- 上下文：`{_one_line(_context_text(context), 1500)}`",
    ]
    if paused:
        lines.append(
            f"- 状态：连续失败达到 {pause_at} 次，已暂停{pause_label}。"
            "修复依赖后请重启服务恢复。"
        )
    else:
        lines.append(f"- 状态：{retry_delay} 秒后继续重试。")
    return "\n".join(lines)


async def send_lark_alert(
    policy: Dict[str, Any], title: str, content: str
) -> bool:
    """Send one operational alert through the configured Lark/Feishu webhook."""
    if not policy.get("lark_enabled", True):
        logger.warning("lark alert skipped: lark_enabled=false")
        return False

    api_key_name = str(policy.get("lark_api_key_name") or "FEISHU_WEBHOOK_URL")
    if not str(os.environ.get(api_key_name) or "").strip():
        logger.error(
            "lark alert failed: webhook environment variable is missing key_name=%s",
            api_key_name,
        )
        return False

    platform = FeishuPlatform(
        {
            "enabled": True,
            "apiKeyName": api_key_name,
            "request_timeout": int(policy.get("lark_timeout_seconds", 30)),
        }
    )
    try:
        await platform.send(content, title)
    except Exception as error:  # noqa: BLE001 - alert delivery must not hide the outage
        logger.error(
            "lark alert delivery failed key_name=%s error_type=%s error=%r",
            api_key_name,
            type(error).__name__,
            _one_line(error),
        )
        return False
    return True


async def _retry_ai_call(
    *,
    stage: str,
    operation: str,
    config: Dict[str, Any],
    call: Callable[[], Awaitable[T]],
    context: Optional[Dict[str, Any]] = None,
    controller: _FailureController,
    pipeline: str = "",
) -> T:
    """Retry one AI call under an isolated failure controller.

    Every failed attempt and state transition is logged as one structured line.
    Failures 3, 6 and 9 send Lark alerts. The ninth consecutive failure writes
    the controller's pause marker. A successful call resets the counter.
    """
    log_context = {"pipeline": pipeline or stage}
    policy = _resolve_policy(config)
    retry_delay = int(policy["retry_delay_seconds"])
    alert_every = int(policy["alert_after_failures"])
    pause_after_alerts = int(policy["pause_after_alerts"])

    attempt = 0
    while True:
        if controller.sync_from_shared():
            state = controller.state
            raise AiProcessingPausedError(
                f"{controller.subject} is paused for component={stage}: "
                f"{state.pause_reason}",
                state=state,
            )
        attempt += 1
        try:
            result = await call()
        except asyncio.CancelledError:
            raise
        except AiProcessingPausedError:
            raise
        except Exception as error:  # noqa: BLE001 - policy decides retry or pause
            failure_count = controller.state.consecutive_failures + 1
            alert_due = failure_count % alert_every == 0
            alert_number = (
                failure_count // alert_every
                if alert_due
                else controller.state.alerts_triggered
            )
            paused = alert_due and alert_number >= pause_after_alerts
            pause_at = alert_every * pause_after_alerts
            if paused:
                paused_state = AiFailureState(
                    consecutive_failures=failure_count,
                    alerts_triggered=alert_number,
                    paused=True,
                    pause_reason=(
                        f"{failure_count} consecutive {stage} failures; "
                        f"last error: {type(error).__name__}: {_one_line(error, 500)}"
                    ),
                    shared_applied=True,
                )
                shared_applied = _write_shared_pause(
                    controller.pause_path, paused_state
                )
                controller.state = (
                    paused_state
                    if shared_applied
                    else AiFailureState(
                        consecutive_failures=failure_count,
                        alerts_triggered=alert_number,
                        paused=True,
                        pause_reason=paused_state.pause_reason,
                    )
                )
            else:
                controller.state = AiFailureState(
                    consecutive_failures=failure_count,
                    alerts_triggered=(
                        alert_number
                        if alert_due
                        else controller.state.alerts_triggered
                    ),
                    paused=False,
                    pause_reason="",
                )

            next_retry = "" if paused else _utc_after(retry_delay)
            logger.warning(
                "ai call failed control=%s stage=%s operation=%s attempt=%d "
                "consecutive_failures=%d pause_at=%d alert_due=%s "
                "alert_number=%d paused=%s retry_delay_seconds=%d "
                "next_retry_at=%s error_type=%s error=%r context=%s",
                controller.name,
                stage,
                operation,
                attempt,
                failure_count,
                pause_at,
                alert_due,
                alert_number,
                paused,
                retry_delay,
                next_retry or "-",
                type(error).__name__,
                _one_line(error),
                _context_text(context),
                extra=log_context,
            )

            if alert_due:
                title = (
                    f"News Agent 报警 {alert_number}/{pause_after_alerts}"
                    + (f" - 已暂停{controller.pause_label}" if paused else "")
                )
                content = _alert_content(
                    stage=stage,
                    operation=operation,
                    failure_count=failure_count,
                    alert_number=alert_number,
                    alert_every=alert_every,
                    pause_after_alerts=pause_after_alerts,
                    retry_delay=retry_delay,
                    error=error,
                    context=context,
                    paused=paused,
                    pause_label=controller.pause_label,
                )
                sent = await send_lark_alert(policy, title, content)
                if sent:
                    logger.info(
                        "lark alert sent control=%s stage=%s alert_number=%d "
                        "consecutive_failures=%d paused=%s",
                        controller.name,
                        stage,
                        alert_number,
                        failure_count,
                        paused,
                        extra=log_context,
                    )

            if paused:
                logger.critical(
                    "ai processing paused control=%s stage=%s "
                    "consecutive_failures=%d "
                    "alerts=%d pause_at=%d reason=%r",
                    controller.name,
                    stage,
                    failure_count,
                    alert_number,
                    pause_at,
                    controller.state.pause_reason,
                    extra=log_context,
                )
                raise AiProcessingPausedError(
                    f"{controller.subject} paused after {failure_count} consecutive "
                    f"{stage} failures; fix the dependency and restart the service",
                    state=controller.state,
                ) from error

            if retry_delay > 0:
                await asyncio.sleep(retry_delay)
            continue

        previous_failures = controller.state.consecutive_failures
        previous_alerts = controller.state.alerts_triggered
        if not controller.state.paused:
            controller.state = AiFailureState()
        if previous_failures:
            logger.info(
                "ai call recovered control=%s stage=%s operation=%s "
                "previous_consecutive_failures=%d previous_alerts=%d context=%s",
                controller.name,
                stage,
                operation,
                previous_failures,
                previous_alerts,
                _context_text(context),
                extra=log_context,
            )
        return result


async def retry_ai_call(
    *,
    stage: str,
    operation: str,
    config: Dict[str, Any],
    call: Callable[[], Awaitable[T]],
    context: Optional[Dict[str, Any]] = None,
    pipeline: str = "",
) -> T:
    """Retry a decision or scoring call under the shared processing guard."""
    return await _retry_ai_call(
        stage=stage,
        operation=operation,
        config=config,
        call=call,
        context=context,
        controller=_processing_controller,
        pipeline=pipeline,
    )


async def retry_future_signal_call(
    *,
    stage: str,
    operation: str,
    config: Dict[str, Any],
    call: Callable[[], Awaitable[T]],
    context: Optional[Dict[str, Any]] = None,
    pipeline: str = "future_signals",
) -> T:
    """Retry a Grok call under the independent future-signal guard."""
    return await _retry_ai_call(
        stage=stage,
        operation=operation,
        config=config,
        call=call,
        context=context,
        controller=_future_signals_controller,
        pipeline=pipeline,
    )


def _utc_after(seconds: int) -> str:
    stamp = datetime.now(timezone.utc).timestamp() + max(0, seconds)
    return datetime.fromtimestamp(stamp, tz=timezone.utc).isoformat().replace(
        "+00:00", "Z"
    )
