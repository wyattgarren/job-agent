from __future__ import annotations

import logging
import logging.handlers

from job_agent.logging_conf import configure_logging


def test_configure_logging_with_file_attaches_rotating_handler(tmp_path):
    log_file = tmp_path / "logs" / "test.log"

    # Simulate main()'s own no-args call happening first, same order a
    # real CLI invocation uses -- the later file-based call must still
    # take effect, not be silently swallowed by basicConfig's no-op
    # guard on an already-configured root logger.
    configure_logging()
    configure_logging(log_file=log_file)

    root = logging.getLogger()
    file_handlers = [h for h in root.handlers if isinstance(h, logging.handlers.RotatingFileHandler)]
    assert len(file_handlers) == 1
    assert file_handlers[0].maxBytes == 5_000_000
    assert file_handlers[0].backupCount == 3

    logging.getLogger("test_logging_conf").info("hello")
    assert log_file.exists()
    assert "hello" in log_file.read_text()
