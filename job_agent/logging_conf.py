from __future__ import annotations

import logging
import logging.handlers
from pathlib import Path

_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_MAX_BYTES = 5_000_000
_BACKUP_COUNT = 3


def configure_logging(level: int = logging.INFO, log_file: Path | None = None) -> None:
    # force=True: logging.basicConfig() is a silent no-op if the root
    # logger already has a handler -- main() already calls this once
    # with no log_file before dispatching to a subcommand, so a command
    # that wants file-based logging instead (cmd_scheduled_run,
    # cmd_dashboard) needs its own call here to actually take effect,
    # not be swallowed by the first one.
    if log_file is None:
        logging.basicConfig(level=level, format=_LOG_FORMAT, force=True)
        return

    log_file.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        str(log_file), maxBytes=_MAX_BYTES, backupCount=_BACKUP_COUNT
    )
    logging.basicConfig(level=level, format=_LOG_FORMAT, handlers=[handler], force=True)
