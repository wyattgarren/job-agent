from __future__ import annotations

import argparse
import logging
import time
from pathlib import Path

from job_agent.config import PROJECT_ROOT, get_settings, load_sources
from job_agent.db import get_session, init_db
from job_agent.discover.pipeline import retire_source, run_discovery
from job_agent.discover.source_health import (
    build_source_health,
    configured_sources,
    format_source_health,
)
from job_agent.gaps import build_gap_report, format_gap_report
from job_agent.llm import get_llm_client
from job_agent.llm.base import LLMError
from job_agent.logging_conf import configure_logging
from job_agent.models import ScheduledRunStatus
from job_agent.network import ConnectionsFileError, import_connections, owner_counts, remove_owner
from job_agent.notify.ntfy import send_notification
from job_agent.resume import load_master_resume
from job_agent.runner.lock import RUN_LOCK_PATH, run_lock
from job_agent.runner.loop import run_cycle, run_for_duration
from job_agent.runner.network import wait_for_internet
from job_agent.runner.run_history import (
    finish_scheduled_run,
    start_scheduled_run,
    status_from_stage_results,
)
from job_agent.runner.summary import build_scheduled_run_summary
from job_agent.scheduling.launchd import (
    DASHBOARD_LABEL,
    SCHEDULED_LABEL,
    InstallError,
    install,
    kickstart,
    render_dashboard_plist,
    render_scheduled_plist,
    status_summary,
    uninstall,
)
from job_agent.score import score_pending_jobs
from job_agent.tailor.pipeline import tailor_scored_jobs
from job_agent.update import UpdateError, format_pull, pull, restart_dashboard

logger = logging.getLogger(__name__)

SCHEDULED_LOG_PATH = PROJECT_ROOT / "logs" / "scheduled.log"
DASHBOARD_LOG_PATH = PROJECT_ROOT / "logs" / "dashboard.log"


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


def cmd_retire_source(args: argparse.Namespace) -> None:
    settings = get_settings()
    init_db(settings.database_path)
    total = 0
    with get_session(settings.database_path) as session:
        for name in args.names:
            count = retire_source(session, settings, name)
            logger.info("%s: expired %d job(s)", name, count)
            total += count
    logger.info("Retired %d source(s), expired %d job(s) in all", len(args.names), total)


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


def cmd_run(args: argparse.Namespace) -> None:
    settings = get_settings()
    init_db(settings.database_path)
    with run_lock(RUN_LOCK_PATH) as acquired:
        if not acquired:
            logger.warning("Another run is already in progress -- skipping this one.")
            return
        with get_session(settings.database_path) as session:
            # run_for_duration already logs the summary internally before
            # returning; don't touch run_log's attributes here -- the session
            # that loaded it is closed by this point, and SQLAlchemy expires
            # attributes on commit, so any access would try (and fail) to
            # lazily reload from a session that's no longer open.
            run_for_duration(session, settings, hours=args.hours)


def cmd_scheduled_run(args: argparse.Namespace) -> None:
    # File-based logging first, before anything else can log or fail --
    # nobody is watching a terminal for this invocation.
    configure_logging(log_file=SCHEDULED_LOG_PATH)
    settings = get_settings()
    # Before anything can skip or fail, so the dashboard's run-status card
    # can show every scheduled run, including the ones that never got going.
    init_db(settings.database_path)
    run_id = start_scheduled_run(settings.database_path)
    try:
        _scheduled_run_body(settings, run_id)
    except Exception as exc:
        finish_scheduled_run(
            settings.database_path, run_id, ScheduledRunStatus.FAILED,
            detail=f"crashed: {exc or type(exc).__name__}",
        )
        raise


def _scheduled_run_body(settings, run_id: int | None) -> None:
    db = settings.database_path
    with run_lock(RUN_LOCK_PATH) as acquired:
        if not acquired:
            logger.warning("Another run is already in progress -- skipping this scheduled run.")
            finish_scheduled_run(
                db, run_id, ScheduledRunStatus.SKIPPED, detail="another run was already in progress"
            )
            return

        if not wait_for_internet(
            max_wait_seconds=settings.schedule.internet_wait_minutes * 60,
            check_interval_seconds=settings.schedule.internet_check_interval_seconds,
        ):
            logger.warning(
                "No internet after waiting %.0f minutes -- skipping this scheduled run.",
                settings.schedule.internet_wait_minutes,
            )
            send_notification(settings, "skipped: no internet")
            finish_scheduled_run(db, run_id, ScheduledRunStatus.SKIPPED, detail="no internet")
            return

        llm = get_llm_client(settings)
        health_check_passed = False
        for attempt in range(2):
            try:
                llm.complete("Reply with exactly the word: OK", timeout_s=60)
                health_check_passed = True
                break
            except LLMError as exc:
                if attempt == 0:
                    logger.warning(
                        "Claude CLI health check failed (attempt 1/2): %s -- retrying in 15s", exc
                    )
                    time.sleep(15)
                else:
                    logger.error("Claude CLI health check failed: %s", exc)

        if not health_check_passed:
            send_notification(settings, "scheduled run failed: claude CLI not working (check login)")
            finish_scheduled_run(
                db, run_id, ScheduledRunStatus.FAILED,
                detail="claude CLI not working (check login)",
            )
            return
        logger.info("Claude CLI health check passed.")

        with get_session(db) as session:
            stage_results = run_cycle(settings) or {}
            summary = build_scheduled_run_summary(session)
        logger.info(summary)
        send_notification(settings, summary)
        status, detail = status_from_stage_results(stage_results)
        finish_scheduled_run(
            db, run_id, status, detail=detail, stage_results=stage_results, summary_text=summary
        )


def cmd_gaps(args: argparse.Namespace) -> None:
    settings = get_settings()
    init_db(settings.database_path)
    with get_session(settings.database_path) as session:
        report = build_gap_report(session, load_master_resume(), days=args.days)
    print(format_gap_report(report, limit=args.limit))


def cmd_sources(args: argparse.Namespace) -> None:
    settings = get_settings()
    init_db(settings.database_path)
    with get_session(settings.database_path) as session:
        sources = configured_sources(load_sources(), settings.filters.location.accept_remote_us)
        rows = build_source_health(session, sources, recent=args.runs)
    print(format_source_health(rows))


def cmd_network_import(args: argparse.Namespace) -> None:
    settings = get_settings()
    init_db(settings.database_path)
    with get_session(settings.database_path) as session:
        try:
            count = import_connections(session, args.csv_path, args.owner)
        except (ConnectionsFileError, OSError) as exc:
            raise SystemExit(f"Import failed: {exc}") from exc
    print(f"Imported {count} connection(s) for {args.owner.strip()}.")


def cmd_network_list(args: argparse.Namespace) -> None:
    settings = get_settings()
    init_db(settings.database_path)
    with get_session(settings.database_path) as session:
        counts = owner_counts(session)
    if not counts:
        print("No networks imported yet. See `python -m job_agent network import --help`.")
        return
    for owner, count in counts:
        print(f"{owner}: {count} connection(s)")


def cmd_network_remove(args: argparse.Namespace) -> None:
    settings = get_settings()
    init_db(settings.database_path)
    with get_session(settings.database_path) as session:
        count = remove_owner(session, args.owner)
    print(f"Removed {count} connection(s) for {args.owner}.")


def cmd_dashboard(args: argparse.Namespace) -> None:
    import uvicorn

    configure_logging(log_file=DASHBOARD_LOG_PATH)
    settings = get_settings()
    init_db(settings.database_path)
    uvicorn.run("job_agent.dashboard.app:app", host=args.host, port=args.port, reload=False)


def _install_agent(label: str, plist_xml: str) -> None:
    try:
        path = install(label, plist_xml)
    except InstallError as exc:
        print(f"Install failed: {exc}")
        raise SystemExit(1) from exc
    print(f"Installed {label} ({path}).")


def cmd_schedule_install(args: argparse.Namespace) -> None:
    settings = get_settings()
    _install_agent(SCHEDULED_LABEL, render_scheduled_plist(settings))
    print(
        f"Runs daily at {settings.schedule.morning_time} and {settings.schedule.evening_time}. "
        "Test it now with `python -m job_agent schedule run-now`, then check the dashboard's "
        f"Runs page and {SCHEDULED_LOG_PATH}."
    )


def cmd_schedule_uninstall(args: argparse.Namespace) -> None:
    uninstall(SCHEDULED_LABEL)
    print(f"Uninstalled {SCHEDULED_LABEL}.")


def cmd_schedule_status(args: argparse.Namespace) -> None:
    settings = get_settings()
    print(status_summary(SCHEDULED_LABEL, render_scheduled_plist(settings)))
    print(status_summary(DASHBOARD_LABEL, render_dashboard_plist(settings)))


def cmd_schedule_run_now(args: argparse.Namespace) -> None:
    try:
        kickstart(SCHEDULED_LABEL)
    except InstallError as exc:
        print(str(exc))
        raise SystemExit(1) from exc
    print(
        "Started a scheduled run in the background. It shows on the Runs page right away "
        f"and logs to {SCHEDULED_LOG_PATH}."
    )


def cmd_schedule_install_dashboard(args: argparse.Namespace) -> None:
    settings = get_settings()
    _install_agent(DASHBOARD_LABEL, render_dashboard_plist(settings))


def cmd_schedule_uninstall_dashboard(args: argparse.Namespace) -> None:
    uninstall(DASHBOARD_LABEL)
    print(f"Uninstalled {DASHBOARD_LABEL}.")


def cmd_update(args: argparse.Namespace) -> None:
    try:
        result = pull()
    except UpdateError as exc:
        print(str(exc))
        raise SystemExit(1) from exc
    print(format_pull(result))
    if result.dependencies_changed:
        # New code may import packages the venv doesn't have yet; restarting
        # now would just crash the dashboard.
        print("Dashboard not restarted.")
        raise SystemExit(1)
    try:
        restart_dashboard()
    except UpdateError as exc:
        print(str(exc))
        raise SystemExit(1) from exc
    port = get_settings().schedule.dashboard_port
    print(f"Dashboard restarted: http://127.0.0.1:{port}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m job_agent")
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_db_parser = subparsers.add_parser("init-db", help="Create database tables.")
    init_db_parser.set_defaults(func=cmd_init_db)

    discover_parser = subparsers.add_parser(
        "discover", help="Fetch jobs from configured ATS boards and store new ones."
    )
    discover_parser.set_defaults(func=cmd_discover)

    retire_parser = subparsers.add_parser(
        "retire-source",
        help="Expire every not-yet-applied job from sources removed from sources.yaml.",
    )
    retire_parser.add_argument("names", nargs="+", help='Source name(s) as in sources.yaml, e.g. "Kelly".')
    retire_parser.set_defaults(func=cmd_retire_source)

    score_parser = subparsers.add_parser(
        "score", help="Score all DISCOVERED jobs against the master resume."
    )
    score_parser.set_defaults(func=cmd_score)

    tailor_parser = subparsers.add_parser(
        "tailor", help="Tailor resume/cover letter PDFs for all SCORED jobs."
    )
    tailor_parser.set_defaults(func=cmd_tailor)

    run_parser = subparsers.add_parser(
        "run", help="Run discover->score->tailor in a loop for N hours."
    )
    run_parser.add_argument("--hours", type=float, required=True)
    run_parser.set_defaults(func=cmd_run)

    scheduled_run_parser = subparsers.add_parser(
        "scheduled-run",
        help="One discover->score->tailor pass, for the launchd schedule. "
        "Skips cleanly if another run is in progress or there's no internet.",
    )
    scheduled_run_parser.set_defaults(func=cmd_scheduled_run)

    gaps_parser = subparsers.add_parser(
        "gaps",
        help="Rank the certs/skills/experience most often missing from jobs rejected as "
        "out of reach. No LLM calls.",
    )
    gaps_parser.add_argument("--limit", type=int, default=15, help="Rows per section (default 15).")
    gaps_parser.add_argument(
        "--days", type=int, default=None, help="Only jobs discovered in the last N days."
    )
    gaps_parser.set_defaults(func=cmd_gaps)

    sources_parser = subparsers.add_parser(
        "sources",
        help="Per-board health from recent discover runs: fetched, matched, new, errors. "
        "Dead boards (3 runs in a row failing or fetching 0) are listed first. No LLM calls.",
    )
    sources_parser.add_argument(
        "--runs", type=int, default=5, help="Recent runs per board to look at (default 5)."
    )
    sources_parser.set_defaults(func=cmd_sources)

    network_parser = subparsers.add_parser(
        "network",
        help="Import LinkedIn Connections.csv exports to flag jobs where you know someone.",
    )
    network_subparsers = network_parser.add_subparsers(dest="network_action", required=True)
    network_import_parser = network_subparsers.add_parser(
        "import",
        help="Load a Connections.csv from LinkedIn's 'Get a copy of your data' export. "
        "Replaces that owner's earlier import. Emails are not stored. Exports requested after "
        "2026-12-20 have no companies, so they are refused.",
    )
    network_import_parser.add_argument("csv_path", type=Path, help="Path to Connections.csv.")
    network_import_parser.add_argument(
        "--owner", default="Me", help='Whose network this is, e.g. "Dad" (default "Me").'
    )
    network_import_parser.set_defaults(func=cmd_network_import)
    network_subparsers.add_parser(
        "list", help="Show each imported network and its size."
    ).set_defaults(func=cmd_network_list)
    network_remove_parser = network_subparsers.add_parser(
        "remove", help="Delete one person's imported network."
    )
    network_remove_parser.add_argument("--owner", required=True)
    network_remove_parser.set_defaults(func=cmd_network_remove)

    dashboard_parser = subparsers.add_parser("dashboard", help="Run the approval dashboard web server.")
    dashboard_parser.add_argument("--host", default="127.0.0.1")
    dashboard_parser.add_argument("--port", type=int, default=8000)
    dashboard_parser.set_defaults(func=cmd_dashboard)

    update_parser = subparsers.add_parser(
        "update",
        help="git pull (fast-forward only) and restart the dashboard LaunchAgent.",
    )
    update_parser.set_defaults(func=cmd_update)

    schedule_parser = subparsers.add_parser("schedule", help="Manage the launchd schedule.")
    schedule_subparsers = schedule_parser.add_subparsers(dest="schedule_action", required=True)

    schedule_subparsers.add_parser(
        "install", help="Install the twice-daily discover/score/tailor LaunchAgent."
    ).set_defaults(func=cmd_schedule_install)
    schedule_subparsers.add_parser(
        "uninstall", help="Uninstall the twice-daily LaunchAgent."
    ).set_defaults(func=cmd_schedule_uninstall)
    schedule_subparsers.add_parser(
        "status",
        help="Show whether both LaunchAgents are loaded, their last exit code, and whether "
        "their paths still match this checkout.",
    ).set_defaults(func=cmd_schedule_status)
    schedule_subparsers.add_parser(
        "run-now", help="Start the scheduled run immediately through launchd, to test the install."
    ).set_defaults(func=cmd_schedule_run_now)
    schedule_subparsers.add_parser(
        "install-dashboard", help="Install the always-on dashboard LaunchAgent."
    ).set_defaults(func=cmd_schedule_install_dashboard)
    schedule_subparsers.add_parser(
        "uninstall-dashboard", help="Uninstall the always-on dashboard LaunchAgent."
    ).set_defaults(func=cmd_schedule_uninstall_dashboard)

    return parser


def main() -> None:
    configure_logging()
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
