from __future__ import annotations

import fcntl
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Generator

from job_agent.config import PROJECT_ROOT

RUN_LOCK_PATH = PROJECT_ROOT / "run.lock"


def try_acquire_run_lock(path: Path = RUN_LOCK_PATH) -> IO | None:
    """Non-blocking. Returns the open (still-locked) file handle on
    success, or None if another process already holds it. The caller
    owns the handle and must release_run_lock() it when done -- this is
    the low-level form for a lock that must outlive one function's stack
    frame (e.g. a background thread); use run_lock() below for the
    common synchronous case.

    fcntl.flock is tied to the open file description, not the process --
    it's automatically released if the holding process dies, so this
    can't go stale the way a plain "does this file exist" lock could.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # "a+", not "w": opening with "w" would truncate the holder's PID
    # (see read_lock_holder) before we even know whether we got the lock.
    fd = open(path, "a+")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fd.close()
        return None
    fd.seek(0)
    fd.truncate()
    fd.write(str(os.getpid()))
    fd.flush()
    return fd


def release_run_lock(fd: IO) -> None:
    fd.seek(0)
    fd.truncate()
    fd.flush()
    fcntl.flock(fd, fcntl.LOCK_UN)
    fd.close()


def read_lock_holder(path: Path = RUN_LOCK_PATH) -> int | None:
    """PID of the process holding the run lock, or None if no run is going.

    Read-only: never takes the lock, so looking can't make a run that
    starts at the same moment skip. The holder writes its PID on acquire
    and clears it on release. A PID left behind by a killed process is
    ignored when that process no longer exists, or when the OS has since
    given the same PID to some other program (macOS reuses PIDs), so a
    force-killed run can't leave Run now stuck on "busy".
    """
    try:
        text = path.read_text().strip()
    except OSError:
        return None
    if not text.isdigit():
        return None
    pid = int(text)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass  # exists, owned by someone else
    if not _is_job_agent_process(pid):
        return None
    return pid


def _is_job_agent_process(pid: int) -> bool:
    """True if `pid` is a job_agent process (every lock holder runs as
    `python -m job_agent ...`). When the command line can't be read at
    all, say True: a stuck "busy" is safer than two runs at once."""
    if pid == os.getpid():
        return True
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return True
    command = result.stdout.strip()
    if result.returncode != 0 or not command:
        return False  # exited between the kill check and ps
    return "job_agent" in command


@contextmanager
def run_lock(path: Path = RUN_LOCK_PATH) -> Generator[bool, None, None]:
    """Yields True if the lock was acquired (held for the `with` block's
    duration, released automatically after), or False if another run is
    already in progress -- callers must check the yielded value and skip
    their work on False, never assume success."""
    fd = try_acquire_run_lock(path)
    if fd is None:
        yield False
        return
    try:
        yield True
    finally:
        release_run_lock(fd)
