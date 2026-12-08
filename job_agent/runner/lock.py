from __future__ import annotations

import fcntl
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
    fd = open(path, "w")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fd.close()
        return None
    return fd


def release_run_lock(fd: IO) -> None:
    fcntl.flock(fd, fcntl.LOCK_UN)
    fd.close()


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
