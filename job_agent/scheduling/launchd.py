from __future__ import annotations

import logging
import os
import plistlib
import shutil
import subprocess
import time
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


def _domain_target(label: str) -> str:
    return f"gui/{os.getuid()}/{label}"


class InstallError(RuntimeError):
    """Raised when an install can't work, with a message for the user."""


def preflight(plist_xml: str) -> None:
    """Check the paths a plist points at before handing it to launchd.

    launchd fails silently when these are wrong: a missing interpreter or
    working directory means the job never spawns, and a missing log folder
    means nothing is ever written to say why.
    """
    plist = plistlib.loads(plist_xml.encode("utf-8"))
    args = plist.get("ProgramArguments", [])
    interpreter = next((a for a in args if a.endswith(("python", "python3"))), None)
    if interpreter and not Path(interpreter).exists():
        raise InstallError(
            f"{interpreter} does not exist. Create the venv first: "
            f"python3 -m venv .venv && .venv/bin/pip install -e ."
        )
    workdir = plist.get("WorkingDirectory")
    if workdir and not Path(workdir).is_dir():
        raise InstallError(f"Working directory {workdir} does not exist.")
    for key in ("StandardOutPath", "StandardErrorPath"):
        if plist.get(key):
            Path(plist[key]).parent.mkdir(parents=True, exist_ok=True)


_BOOTOUT_WAIT_SECONDS = 5.0
_POLL_SECONDS = 0.25
_BOOTSTRAP_RETRY_DELAY = 2.0
_BOOTSTRAP_ATTEMPTS = 3


def _is_loaded(label: str) -> bool:
    result = subprocess.run(
        ["launchctl", "print", _domain_target(label)], capture_output=True, text=True
    )
    return result.returncode == 0


def _wait_until_unloaded(label: str) -> None:
    """`launchctl bootout` returns before launchd has finished tearing a
    running job down (the dashboard is KeepAlive, so it usually is
    running). Bootstrapping during that window fails with error 5."""
    deadline = time.monotonic() + _BOOTOUT_WAIT_SECONDS
    while _is_loaded(label) and time.monotonic() < deadline:
        time.sleep(_POLL_SECONDS)


def install(label: str, plist_xml: str) -> Path:
    """Write the plist and (re)load it. Safe to run again: an agent that is
    already loaded, maybe from an old checkout path, is booted out first,
    because `launchctl bootstrap` refuses a label that is already loaded
    ("Bootstrap failed: 5: Input/output error")."""
    preflight(plist_xml)
    LAUNCH_AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    path = _plist_path(label)
    # check=False: bootout errors harmlessly when the label isn't loaded.
    subprocess.run(
        ["launchctl", "bootout", _domain_target(label)], check=False, capture_output=True
    )
    _wait_until_unloaded(label)
    # A label left disabled (e.g. by `launchctl disable` or an old unload -w)
    # also makes bootstrap fail with error 5; enabling is a no-op otherwise.
    subprocess.run(
        ["launchctl", "enable", _domain_target(label)], check=False, capture_output=True
    )
    path.write_text(plist_xml)
    for attempt in range(1, _BOOTSTRAP_ATTEMPTS + 1):
        result = subprocess.run(
            ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            break
        if result.returncode != 5 or attempt == _BOOTSTRAP_ATTEMPTS:
            raise InstallError(
                f"launchctl bootstrap failed ({result.returncode}): "
                f"{(result.stderr or result.stdout or '').strip()} "
                f"If it keeps failing, run `launchctl bootout {_domain_target(label)}`, "
                "wait a few seconds, and try again."
            )
        logger.info("bootstrap returned 5 (attempt %d); retrying", attempt)
        time.sleep(_BOOTSTRAP_RETRY_DELAY)
        _wait_until_unloaded(label)
    logger.info("Installed and bootstrapped %s (%s)", label, path)
    return path


def uninstall(label: str) -> None:
    # check=False: bootout fails harmlessly if it's already not loaded
    # (e.g. a previous uninstall was interrupted after this point) --
    # the plist file should still be removed either way.
    subprocess.run(["launchctl", "bootout", _domain_target(label)], check=False)
    path = _plist_path(label)
    if path.exists():
        path.unlink()
    logger.info("Uninstalled %s", label)


def kickstart(label: str) -> None:
    """Start the agent right now, the same way launchd would at a scheduled time."""
    result = subprocess.run(
        ["launchctl", "kickstart", _domain_target(label)], capture_output=True, text=True
    )
    if result.returncode != 0:
        raise InstallError(
            f"{label} is not loaded. Run `python -m job_agent schedule install` first. "
            f"({(result.stderr or '').strip()})"
        )


def installed_paths_problem(label: str, expected_xml: str) -> str | None:
    """Compare the plist on disk with the one this checkout would write.

    Returns a sentence describing the mismatch, or None when they agree.
    Catches the case where the repo folder moved after install, so the
    agent still points at the old path and never runs.
    """
    path = _plist_path(label)
    if not path.exists():
        return f"No plist at {path}. Run `python -m job_agent schedule install`."
    try:
        installed = plistlib.loads(path.read_bytes())
    except Exception as exc:  # noqa: BLE001 - any parse failure means reinstall
        return f"{path} could not be read ({exc}). Reinstall it."
    expected = plistlib.loads(expected_xml.encode("utf-8"))
    for key in ("ProgramArguments", "WorkingDirectory", "StartCalendarInterval"):
        if installed.get(key) != expected.get(key):
            return (
                f"The installed {key} doesn't match this checkout "
                f"({installed.get(key)!r} vs {expected.get(key)!r}). "
                "Run `python -m job_agent schedule install` again."
            )
    return None


def status(label: str) -> str:
    result = subprocess.run(
        ["launchctl", "print", _domain_target(label)], capture_output=True, text=True
    )
    if result.returncode != 0:
        return f"{label}: not loaded"
    return result.stdout


def status_summary(label: str, expected_xml: str) -> str:
    """Short, readable status: loaded or not, last exit code, and any path mismatch."""
    raw = status(label)
    lines = [f"{label}"]
    if raw.endswith("not loaded"):
        lines.append("  loaded: no")
    else:
        lines.append("  loaded: yes")
        for field in ("state", "runs", "last exit code"):
            match = next(
                (ln.strip() for ln in raw.splitlines() if ln.strip().startswith(f"{field} =")),
                None,
            )
            if match:
                lines.append(f"  {match}")
    lines.append(f"  plist: {_plist_path(label)}")
    problem = installed_paths_problem(label, expected_xml)
    lines.append(f"  problem: {problem}" if problem else "  paths: match this checkout")
    return "\n".join(lines)
