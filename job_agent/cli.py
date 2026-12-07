from __future__ import annotations

import argparse
import logging

from job_agent.config import get_settings
from job_agent.db import init_db
from job_agent.logging_conf import configure_logging

logger = logging.getLogger(__name__)


def cmd_init_db(args: argparse.Namespace) -> None:
    settings = get_settings()
    init_db(settings.database_path)
    logger.info("Initialized database at %s", settings.database_path)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m job_agent")
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_db_parser = subparsers.add_parser("init-db", help="Create database tables.")
    init_db_parser.set_defaults(func=cmd_init_db)

    return parser


def main() -> None:
    configure_logging()
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
