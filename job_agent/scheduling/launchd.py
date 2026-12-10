from __future__ import annotations

import logging
import os
import plistlib
import shutil
import subprocess
from pathlib import Path

from job_agent.config import PROJECT_ROOT, Settings

logger = logging.getLogger(__name__)

SCHEDULED_LABEL = "com.wyattgarren.jobagent.scheduled"
DASHBOARD_LABEL = "com.wyattgarren.jobagent.dashboard"

LAUNCH_AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"

_FALLBACK_CLAUDE_DIR = "/opt/homebrew/bin"
_BASE_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"


def python_bin() -> str:
    return str(PROJECT_ROOT / ".venv" / "bin" / "python3")


def safe_path_env() -> str:
    """PATH for the plist's EnvironmentVariables -- launchd's own default
    PATH is minimal and doesn't include wherever `claude` actually lives
    (e.g. /opt/homebrew/bin), so the `claude` CLI subprocess call would
    raise FileNotFoundError under launchd even though it works fine in an
    interactive shell. Resolved at render time via shutil.which, which
    runs with *this* process's real PATH (the terminal's, not launchd's).
    Never includes a DYLD_* key.
    """
    claude_path = shutil.which("claude")
    claude_dir = str(Path(claude_path).parent) if claude_path else _FALLBACK_CLAUDE_DIR
    return f"{claude_dir}:{_BASE_PATH}"


def _parse_hhmm(value: str) -> tuple[int, int]:
    hour_str, minute_str = value.split(":")
    return int(hour_str), int(minute_str)


def render_scheduled_plist(settings: Settings) -> str:
    morning_hour, morning_minute = _parse_hhmm(settings.schedule.morning_time)
    evening_hour, evening_minute = _parse_hhmm(settings.schedule.evening_time)
    log_path = str(PROJECT_ROOT / "logs" / "scheduled.log")
    plist = {
        "Label": SCHEDULED_LABEL,
        # caffeinate -i -s: hold an idle+system sleep assertion for the
        # whole run -- evening scheduled-run failures looked like the Mac
        # dozing off mid-run between sources, not just transient network
        # blips.
        "ProgramArguments": [
            "/usr/bin/caffeinate", "-i", "-s", python_bin(), "-m", "job_agent", "scheduled-run",
        ],
        "WorkingDirectory": str(PROJECT_ROOT),
        "StartCalendarInterval": [
            {"Hour": morning_hour, "Minute": morning_minute},
            {"Hour": evening_hour, "Minute": evening_minute},
        ],
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
        "EnvironmentVariables": {"PATH": safe_path_env()},
    }
    return plistlib.dumps(plist).decode("utf-8")


def render_dashboard_plist(settings: Settings) -> str:
    log_path = str(PROJECT_ROOT / "logs" / "dashboard.log")
    plist = {
        "Label": DASHBOARD_LABEL,
        "ProgramArguments": [
            python_bin(), "-m", "job_agent", "dashboard",
            "--host", "127.0.0.1", "--port", str(settings.schedule.dashboard_port),
        ],
        "WorkingDirectory": str(PROJECT_ROOT),
        "RunAtLoad": True,
        "KeepAlive": True,
        # If the dashboard crash-loops (e.g. the port is already bound by
        # something else), wait 30s between restart attempts instead of
        # spinning as fast as launchd can relaunch it.
        "ThrottleInterval": 30,
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
        "EnvironmentVariables": {"PATH": safe_path_env()},
    }
    return plistlib.dumps(plist).decode("utf-8")


def _plist_path(label: str) -> Path:
    return LAUNCH_AGENTS_DIR / f"{label}.plist"


def install(label: str, plist_xml: str) -> None:
    LAUNCH_AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    path = _plist_path(label)
    path.write_text(plist_xml)
    uid = os.getuid()
    subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(path)], check=True)
    logger.info("Installed and bootstrapped %s (%s)", label, path)


def uninstall(label: str) -> None:
    uid = os.getuid()
    # check=False: bootout fails harmlessly if it's already not loaded
    # (e.g. a previous uninstall was interrupted after this point) --
    # the plist file should still be removed either way.
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], check=False)
    path = _plist_path(label)
    if path.exists():
        path.unlink()
    logger.info("Uninstalled %s", label)


def status(label: str) -> str:
    uid = os.getuid()
    result = subprocess.run(
        ["launchctl", "print", f"gui/{uid}/{label}"], capture_output=True, text=True
    )
    if result.returncode != 0:
        return f"{label}: not loaded"
    return result.stdout
