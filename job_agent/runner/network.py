from __future__ import annotations

import logging
import socket
import time

logger = logging.getLogger(__name__)

_PROBE_HOST = "1.1.1.1"
_PROBE_PORT = 443
_PROBE_TIMEOUT_SECONDS = 5


def _is_online() -> bool:
    # A raw TCP connect, not an HTTP request against any one job board --
    # this must not report "offline" just because e.g. Greenhouse's API
    # happens to be down while the internet itself is fine.
    try:
        socket.create_connection((_PROBE_HOST, _PROBE_PORT), timeout=_PROBE_TIMEOUT_SECONDS).close()
        return True
    except OSError:
        return False


def wait_for_internet(max_wait_seconds: float, check_interval_seconds: float) -> bool:
    deadline = time.monotonic() + max_wait_seconds
    while True:
        if _is_online():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(check_interval_seconds)
