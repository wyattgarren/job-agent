from __future__ import annotations

import argparse
import logging

from job_agent.config import get_settings
from job_agent.db import get_session, init_db
from job_agent.discover.pipeline import run_discovery
from job_agent.logging_conf import configure_logging

logger = logging.getLogger(__name__)


def cmd_init_db(args: argparse.Namespace) -> None:
    settings = get_settings()
    init_db(settings.database_path)
    logger.info("Initialized database at %s", settings.database_path)


def cmd_discover(args: argparse.Namespace) -> None:
    settings = get_settings()
    init_db(settings.database_path)
    with get_session(settings.database_path) as session:
        discovered = run_discovery(session, settings)
    logger.info("Discovered %d new job(s)", len(discovered))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m job_agent")
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_db_parser = subparsers.add_parser("init-db", help="Create database tables.")
    init_db_parser.set_defaults(func=cmd_init_db)

    discover_parser = subparsers.add_parser(
        "discover", help="Fetch jobs from configured ATS boards and store new ones."
    )
    discover_parser.set_defaults(func=cmd_discover)

    return parser


def main() -> None:
    configure_logging()
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
