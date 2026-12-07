"""Install and control the web and report-worker services per user."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from src.runtime import PROJECT_ROOT


SERVICE_NAME = "news-agent"
WORKER_SERVICE_NAME = "news-agent-worker"
MAC_WEB_LABEL = "com.news-agent.local"
MAC_WORKER_LABEL = "com.news-agent.worker"
WINDOWS_WEB_TASK = "News Agent Web"
WINDOWS_WORKER_TASK = "News Agent Worker"


def _python_path() -> Path:
    candidate = PROJECT_ROOT / ".venv" / (
        "Scripts/python.exe" if os.name == "nt" else "bin/python"
    )
    return candidate if candidate.exists() else Path(sys.executable)


def _mac_plist(label: str, command: str) -> str:
    executable = str(_python_path())
    host_args = (
        "<string>--host</string><string>127.0.0.1</string>"
        if command == "serve"
        else ""
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict><key>Label</key><string>{label}</string>
<key>ProgramArguments</key><array><string>{executable}</string><string>-m</string><string>src.main</string><string>{command}</string>{host_args}</array>
<key>WorkingDirectory</key><string>{PROJECT_ROOT}</string><key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
</dict></plist>"""


def _install_macos() -> str:
    directory = Path.home() / "Library" / "LaunchAgents"
    directory.mkdir(parents=True, exist_ok=True)
    for label, command in ((MAC_WEB_LABEL, "serve"), (MAC_WORKER_LABEL, "worker")):
        target = directory / f"{label}.plist"
        target.write_text(_mac_plist(label, command), encoding="utf-8")
        subprocess.run(
            ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(target)],
            check=False,
            capture_output=True,
        )
    return f"installed LaunchAgents for web and worker in {directory}"


def _windows_task_command(command: str) -> str:
    executable = str(_python_path())
    suffix = " --host 127.0.0.1" if command == "serve" else ""
    return (
        f'cmd /d /c "cd /d "{PROJECT_ROOT}" && '
        f'"{executable}" -m src.main {command}{suffix}"'
    )


def _install_windows() -> str:
    for task_name, command in (
        (WINDOWS_WEB_TASK, "serve"),
        (WINDOWS_WORKER_TASK, "worker"),
    ):
        subprocess.run(
            [
                "schtasks",
                "/Create",
                "/F",
                "/SC",
                "ONLOGON",
                "/TN",
                task_name,
                "/TR",
                _windows_task_command(command),
            ],
            check=True,
        )
    subprocess.run(["schtasks", "/Delete", "/F", "/TN", "News Agent"], check=False)
    return "installed Windows Task Scheduler tasks for web and worker"


def _linux_unit(description: str, command: str) -> str:
    executable = str(_python_path())
    suffix = " --host 127.0.0.1" if command == "serve" else ""
    return f"""[Unit]
Description={description}
After=network-online.target

[Service]
Type=simple
WorkingDirectory={PROJECT_ROOT}
ExecStart={executable} -m src.main {command}{suffix}
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
"""


def _install_linux() -> str:
    directory = Path.home() / ".config" / "systemd" / "user"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{SERVICE_NAME}.service").write_text(
        _linux_unit("News Agent web and MCP service", "serve"), encoding="utf-8"
    )
    (directory / f"{WORKER_SERVICE_NAME}.service").write_text(
        _linux_unit("News Agent report processing worker", "worker"), encoding="utf-8"
    )
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(
        [
            "systemctl",
            "--user",
            "enable",
            "--now",
            f"{SERVICE_NAME}.service",
            f"{WORKER_SERVICE_NAME}.service",
        ],
        check=True,
    )
    return "installed user systemd services for web and worker"


def install() -> str:
    if sys.platform == "darwin":
        return _install_macos()
    if os.name == "nt":
        return _install_windows()
    return _install_linux()


def _uninstall_macos() -> str:
    directory = Path.home() / "Library" / "LaunchAgents"
    for label in (MAC_WEB_LABEL, MAC_WORKER_LABEL):
        subprocess.run(
            ["launchctl", "bootout", f"gui/{os.getuid()}/{label}"],
            check=False,
            capture_output=True,
        )
        (directory / f"{label}.plist").unlink(missing_ok=True)
    return "removed LaunchAgents for web and worker"


def _uninstall_windows() -> str:
    for task_name in (WINDOWS_WEB_TASK, WINDOWS_WORKER_TASK, "News Agent"):
        subprocess.run(["schtasks", "/Delete", "/F", "/TN", task_name], check=False)
    return "removed Windows Task Scheduler tasks for web and worker"


def _uninstall_linux() -> str:
    units = [f"{SERVICE_NAME}.service", f"{WORKER_SERVICE_NAME}.service"]
    subprocess.run(["systemctl", "--user", "disable", *units], check=False)
    # The worker can be inside a long LLM request. Queue the stop and let
    # systemd enforce TimeoutStopSec asynchronously so uninstall exits promptly.
    subprocess.run(
        ["systemctl", "--user", "stop", "--no-block", *units], check=False
    )
    directory = Path.home() / ".config" / "systemd" / "user"
    for unit in units:
        (directory / unit).unlink(missing_ok=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    return "removed user systemd services for web and worker"


def uninstall() -> str:
    if sys.platform == "darwin":
        return _uninstall_macos()
    if os.name == "nt":
        return _uninstall_windows()
    return _uninstall_linux()


def start() -> str:
    if sys.platform == "darwin":
        for label in (MAC_WEB_LABEL, MAC_WORKER_LABEL):
            subprocess.run(
                ["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{label}"],
                check=True,
            )
        return "started LaunchAgents for web and worker"
    if os.name == "nt":
        for task_name in (WINDOWS_WEB_TASK, WINDOWS_WORKER_TASK):
            subprocess.run(["schtasks", "/Run", "/TN", task_name], check=True)
        return "started Windows tasks for web and worker"
    subprocess.run(
        [
            "systemctl",
            "--user",
            "start",
            f"{SERVICE_NAME}.service",
            f"{WORKER_SERVICE_NAME}.service",
        ],
        check=True,
    )
    return "started user systemd services for web and worker"


def stop() -> str:
    if sys.platform == "darwin":
        for label in (MAC_WEB_LABEL, MAC_WORKER_LABEL):
            subprocess.run(
                ["launchctl", "kill", "SIGTERM", f"gui/{os.getuid()}/{label}"],
                check=False,
            )
        return "stopped LaunchAgents for web and worker"
    if os.name == "nt":
        for task_name in (WINDOWS_WEB_TASK, WINDOWS_WORKER_TASK):
            subprocess.run(["schtasks", "/End", "/TN", task_name], check=False)
        return "stopped Windows tasks for web and worker"
    subprocess.run(
        [
            "systemctl",
            "--user",
            "stop",
            f"{SERVICE_NAME}.service",
            f"{WORKER_SERVICE_NAME}.service",
        ],
        check=False,
    )
    return "stopped user systemd services for web and worker"


def restart() -> str:
    if sys.platform == "darwin":
        for label in (MAC_WEB_LABEL, MAC_WORKER_LABEL):
            subprocess.run(
                ["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{label}"],
                check=True,
            )
        return "restarted LaunchAgents for web and worker"
    if os.name == "nt":
        for task_name in (WINDOWS_WEB_TASK, WINDOWS_WORKER_TASK):
            subprocess.run(["schtasks", "/End", "/TN", task_name], check=False)
            subprocess.run(["schtasks", "/Run", "/TN", task_name], check=True)
        return "restarted Windows tasks for web and worker"
    subprocess.run(
        [
            "systemctl",
            "--user",
            "restart",
            f"{SERVICE_NAME}.service",
            f"{WORKER_SERVICE_NAME}.service",
        ],
        check=True,
    )
    return "restarted user systemd services for web and worker"


def status() -> str:
    if sys.platform == "darwin":
        outputs = []
        for label in (MAC_WEB_LABEL, MAC_WORKER_LABEL):
            result = subprocess.run(
                ["launchctl", "print", f"gui/{os.getuid()}/{label}"],
                text=True,
                capture_output=True,
            )
            outputs.append(f"[{label}]\n{result.stdout or result.stderr}".rstrip())
        return "\n\n".join(outputs)
    if os.name == "nt":
        outputs = []
        for task_name in (WINDOWS_WEB_TASK, WINDOWS_WORKER_TASK):
            result = subprocess.run(
                ["schtasks", "/Query", "/TN", task_name, "/FO", "LIST"],
                text=True,
                capture_output=True,
            )
            outputs.append(f"[{task_name}]\n{result.stdout or result.stderr}".rstrip())
        return "\n\n".join(outputs)
    outputs = []
    for unit in (f"{SERVICE_NAME}.service", f"{WORKER_SERVICE_NAME}.service"):
        result = subprocess.run(
            ["systemctl", "--user", "status", unit, "--no-pager"],
            text=True,
            capture_output=True,
        )
        outputs.append(f"[{unit}]\n{result.stdout or result.stderr}".rstrip())
    return "\n\n".join(outputs)


def health() -> str:
    """Raise unless both the web and worker processes are running."""
    if sys.platform == "darwin":
        for label in (MAC_WEB_LABEL, MAC_WORKER_LABEL):
            result = subprocess.run(
                ["launchctl", "print", f"gui/{os.getuid()}/{label}"],
                text=True,
                capture_output=True,
            )
            if result.returncode:
                raise RuntimeError(f"LaunchAgent is not running: {label}")
        return "web and worker LaunchAgents are running"
    if os.name == "nt":
        for task_name in (WINDOWS_WEB_TASK, WINDOWS_WORKER_TASK):
            result = subprocess.run(
                ["schtasks", "/Query", "/TN", task_name],
                text=True,
                capture_output=True,
            )
            if result.returncode:
                raise RuntimeError(f"Task Scheduler task is not running: {task_name}")
        return "web and worker Task Scheduler tasks are running"
    for unit in (f"{SERVICE_NAME}.service", f"{WORKER_SERVICE_NAME}.service"):
        result = subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", unit],
            check=False,
        )
        if result.returncode:
            raise RuntimeError(f"systemd user service is not active: {unit}")
    return "web and worker systemd user services are active"
