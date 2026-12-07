from __future__ import annotations

import argparse
import logging

from job_agent.apply.runner import prefill_tailored_jobs, submit_approved_jobs
from job_agent.config import get_settings
from job_agent.db import get_session, init_db
from job_agent.discover.pipeline import run_discovery
from job_agent.logging_conf import configure_logging
from job_agent.runner.loop import run_for_duration
from job_agent.score import score_pending_jobs
from job_agent.tailor.pipeline import tailor_scored_jobs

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


def cmd_score(args: argparse.Namespace) -> None:
    settings = get_settings()
    init_db(settings.database_path)
    with get_session(settings.database_path) as session:
        scored = score_pending_jobs(session, settings)
    logger.info("Scored %d job(s)", len(scored))


def cmd_tailor(args: argparse.Namespace) -> None:
    settings = get_settings()
    init_db(settings.database_path)
    with get_session(settings.database_path) as session:
        tailored = tailor_scored_jobs(session, settings)
    logger.info("Tailored %d job(s)", len(tailored))


def cmd_prefill(args: argparse.Namespace) -> None:
    settings = get_settings()
    init_db(settings.database_path)
    with get_session(settings.database_path) as session:
        prefilled = prefill_tailored_jobs(session, settings, headless=not args.headed)
    logger.info("Prefilled %d job(s)", len(prefilled))


def cmd_submit(args: argparse.Namespace) -> None:
    settings = get_settings()
    init_db(settings.database_path)
    with get_session(settings.database_path) as session:
        submitted = submit_approved_jobs(session, settings)
    logger.info("Processed %d approved job(s)", len(submitted))


def cmd_run(args: argparse.Namespace) -> None:
    settings = get_settings()
    init_db(settings.database_path)
    with get_session(settings.database_path) as session:
        # run_for_duration already logs the summary internally before
        # returning; don't touch run_log's attributes here -- the session
        # that loaded it is closed by this point, and SQLAlchemy expires
        # attributes on commit, so any access would try (and fail) to
        # lazily reload from a session that's no longer open.
        run_for_duration(session, settings, hours=args.hours)


def cmd_dashboard(args: argparse.Namespace) -> None:
    import uvicorn

    settings = get_settings()
    init_db(settings.database_path)
    uvicorn.run("job_agent.dashboard.app:app", host=args.host, port=args.port, reload=False)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m job_agent")
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_db_parser = subparsers.add_parser("init-db", help="Create database tables.")
    init_db_parser.set_defaults(func=cmd_init_db)

    discover_parser = subparsers.add_parser(
        "discover", help="Fetch jobs from configured ATS boards and store new ones."
    )
    discover_parser.set_defaults(func=cmd_discover)

    score_parser = subparsers.add_parser(
        "score", help="Score all DISCOVERED jobs against the master resume."
    )
    score_parser.set_defaults(func=cmd_score)

    tailor_parser = subparsers.add_parser(
        "tailor", help="Tailor resume/cover letter PDFs for all SCORED jobs."
    )
    tailor_parser.set_defaults(func=cmd_tailor)

    prefill_parser = subparsers.add_parser(
        "prefill", help="Prefill applications for all TAILORED jobs via Playwright."
    )
    prefill_parser.add_argument(
        "--headed", action="store_true", help="Show the browser window instead of running headless."
    )
    prefill_parser.set_defaults(func=cmd_prefill)

    submit_parser = subparsers.add_parser(
        "submit", help="Submit all APPROVED jobs (headed browser, final click)."
    )
    submit_parser.set_defaults(func=cmd_submit)

    run_parser = subparsers.add_parser(
        "run", help="Run discover->score->tailor->prefill in a loop for N hours."
    )
    run_parser.add_argument("--hours", type=float, required=True)
    run_parser.set_defaults(func=cmd_run)

    dashboard_parser = subparsers.add_parser("dashboard", help="Run the approval dashboard web server.")
    dashboard_parser.add_argument("--host", default="127.0.0.1")
    dashboard_parser.add_argument("--port", type=int, default=8000)
    dashboard_parser.set_defaults(func=cmd_dashboard)

    return parser


def main() -> None:
    configure_logging()
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
