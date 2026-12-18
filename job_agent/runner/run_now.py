"""Start one discover -> score -> tailor pass from the dashboard's Run now
button, without waiting for the next scheduled time.

The run itself is the same `scheduled-run` command launchd fires: it records
a row on the Runs page, waits for internet, checks the Claude CLI, and takes
the run lock. This module only starts it in the background and refuses to
start a second one while a run is already going.
"""

from __future__ import annotations

import logging
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from job_agent.config import PROJECT_ROOT
from job_agent.runner import lock as run_lock_module
from job_agent.runner.lock import release_run_lock, try_acquire_run_lock
from job_agent.scheduling.launchd import SCHEDULED_LABEL, InstallError, kickstart, python_bin

logger = logging.getLogger(__name__)

SCHEDULED_LOG_PATH = PROJECT_ROOT / "logs" / "scheduled.log"
# A started run takes a moment to grab the run lock. Within this window a
# second click is refused even though the lock still looks free.
START_COOLDOWN_SECONDS = 60

_last_start: float | None = None


@dataclass
class StartResult:
    # "started", "busy" (a run is already going) or "error".
    outcome: str
    message: str

    @property
    def started(self) -> bool:
        return self.outcome == "started"


def run_in_progress(lock_path: Path | None = None) -> bool:
    """True while any run (scheduled, Run now, or `run --hours`) holds the lock.

    Probes by taking the lock and dropping it at once, so it's held for
    microseconds; a scheduled run starting in that instant would skip.
    """
    fd = try_acquire_run_lock(lock_path or run_lock_module.RUN_LOCK_PATH)
    if fd is None:
        return True
    release_run_lock(fd)
    return False


def _recently_started(now: float) -> bool:
    return _last_start is not None and now - _last_start < START_COOLDOWN_SECONDS


def _spawn_directly() -> None:
    # Fallback when the launchd agent isn't installed. A new session so a
    # dashboard restart doesn't take the run down with it.
    SCHEDULED_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    log = open(SCHEDULED_LOG_PATH, "a")  # noqa: SIM115 -- handed to the child
    argv = [python_bin(), "-m", "job_agent", "scheduled-run"]
    if Path("/usr/bin/caffeinate").exists():
        argv = ["/usr/bin/caffeinate", "-i", "-s", *argv]
    subprocess.Popen(
        argv,
        cwd=str(PROJECT_ROOT),
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        start_new_session=True,
    )
    log.close()


def start_run_now(lock_path: Path | None = None) -> StartResult:
    global _last_start
    now = time.monotonic()
    if _recently_started(now) or run_in_progress(lock_path):
        return StartResult("busy", "A run is already in progress. It shows below when it finishes.")
    try:
        # Same path as `schedule run-now`: launchd runs it with the
        # scheduled agent's PATH, caffeinate and log file.
        kickstart(SCHEDULED_LABEL)
    except InstallError as exc:
        logger.info("Scheduled agent not loaded (%s); starting the run directly.", exc)
        try:
            _spawn_directly()
        except OSError as spawn_exc:
            logger.error("Could not start a run: %s", spawn_exc)
            return StartResult("error", f"Could not start a run: {spawn_exc}")
    _last_start = now
    return StartResult("started", "Run started. This page refreshes until it finishes.")


def reset_for_tests() -> None:
    global _last_start
    _last_start = None
