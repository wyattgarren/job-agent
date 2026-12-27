"""Per-board health: what each discover run fetched, matched and added
for every source, and which boards look dead. Pure database reads and
rules, no LLM calls.

Recording is best-effort, like run_history: a failed health write must
never stop discovery itself.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlmodel import Session, delete, select

from job_agent.models import SourceRun, SourceRunStatus

logger = logging.getLogger(__name__)

# A board is called dead once this many of its most recent runs in a row
# errored or fetched nothing.
DEAD_AFTER_RUNS = 3
# How many recent runs the page and CLI summarize per board.
RECENT_RUNS = 5
# Rows older than this are deleted at the start of each discover run, so
# the table stays small (~40 boards x 2 runs a day).
KEEP_DAYS = 60

# Their fetch is already narrowed by the search itself (USAJobs keyword
# search), so an empty result is normal and says nothing about the board.
# Paylocity boards are small employers that often have no openings; a page
# without a job list is an error there, not a 0.
_ZERO_IS_NORMAL_ATS = {"usajobs", "paylocity"}

# Sort order for the page and CLI: worst first.
_LEVEL_ORDER = {"dead": 0, "warn": 1, "none": 2, "ok": 3}


def record_source_run(
    session: Session,
    run_started_at: datetime,
    source: str,
    ats: str,
    status: SourceRunStatus,
    fetched: int = 0,
    matched: int = 0,
    new: int = 0,
    error: str = "",
) -> None:
    try:
        session.add(
            SourceRun(
                run_started_at=run_started_at,
                source=source,
                ats=ats,
                status=status,
                fetched=fetched,
                matched=matched,
                new=new,
                error=error[:300],
            )
        )
        session.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not record source health for %s: %s", source, exc)
        session.rollback()


def prune_source_runs(session: Session, now: datetime | None = None) -> None:
    cutoff = (now or datetime.now(UTC)) - timedelta(days=KEEP_DAYS)
    try:
        session.exec(delete(SourceRun).where(SourceRun.run_started_at < cutoff))
        session.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not prune old source health rows: %s", exc)
        session.rollback()


@dataclass
class SourceHealth:
    source: str
    ats: str
    # dead | warn | ok | none (no runs recorded yet)
    level: str
    note: str
    last_run_at: datetime | None = None
    last_status: str = ""
    fetched: int = 0
    matched: int = 0
    new: int = 0
    # Totals across the recent runs shown.
    recent_runs: int = 0
    recent_matched: int = 0
    recent_new: int = 0


def _is_bad(run: SourceRun) -> bool:
    if run.status in (SourceRunStatus.ERROR, SourceRunStatus.BACKOFF):
        return True
    return run.status == SourceRunStatus.OK and run.fetched == 0 and run.ats not in _ZERO_IS_NORMAL_ATS


def _assess(runs: list[SourceRun]) -> tuple[str, str]:
    """(level, note) for one board from its runs, newest first."""
    latest = runs[0]
    streak = 0
    for run in runs:
        if not _is_bad(run):
            break
        streak += 1
    if streak >= DEAD_AFTER_RUNS:
        if latest.status in (SourceRunStatus.ERROR, SourceRunStatus.BACKOFF):
            return "dead", f"failing {streak} runs in a row: {latest.error or latest.status.value}"
        return "dead", f"0 jobs fetched {streak} runs in a row"
    if latest.status == SourceRunStatus.ERROR:
        return "warn", f"last run failed: {latest.error}"
    if latest.status == SourceRunStatus.BACKOFF:
        return "warn", "skipped last run (backing off after failures)"
    if latest.status == SourceRunStatus.STALE:
        return "warn", latest.error or "newest posting is too old; board skipped"
    if _is_bad(latest):
        return "warn", "0 jobs fetched last run"
    return "ok", ""


def build_source_health(
    session: Session, configured: list[tuple[str, str]], recent: int = RECENT_RUNS
) -> list[SourceHealth]:
    """One row per configured board (name, ats), worst first. Boards
    removed from sources.yaml are left out even if they have old rows."""
    rows: list[SourceHealth] = []
    for name, ats in configured:
        runs = session.exec(
            select(SourceRun)
            .where(SourceRun.source == name)
            .order_by(SourceRun.run_started_at.desc(), SourceRun.id.desc())
            .limit(recent)
        ).all()
        if not runs:
            rows.append(SourceHealth(source=name, ats=ats, level="none", note="no runs recorded yet"))
            continue
        level, note = _assess(runs)
        latest = runs[0]
        rows.append(
            SourceHealth(
                source=name,
                ats=ats,
                level=level,
                note=note,
                last_run_at=latest.run_started_at,
                last_status=latest.status.value,
                fetched=latest.fetched,
                matched=latest.matched,
                new=latest.new,
                recent_runs=len(runs),
                recent_matched=sum(r.matched for r in runs),
                recent_new=sum(r.new for r in runs),
            )
        )
    rows.sort(key=lambda r: (_LEVEL_ORDER[r.level], r.source.lower()))
    return rows


def configured_sources(sources_cfg: dict, accept_remote: bool = True) -> list[tuple[str, str]]:
    """(name, ats) for each board in sources.yaml, named the same way
    run_discovery names them. With accept_remote False, the remote_only
    boards it skips are left out."""
    return [
        (cfg.get("name") or cfg.get("board_token", "unknown"), str(cfg.get("ats", "")))
        for cfg in sources_cfg.get("sources", [])
        if accept_remote or not cfg.get("remote_only")
    ]


def format_source_health(rows: list[SourceHealth]) -> str:
    if not rows:
        return "No sources configured."
    header = f"{'Health':<7} {'Source':<32} {'ATS':<16} {'Fetched':>7} {'Matched':>7} {'New':>4}  Note"
    lines = [header, "-" * len(header)]
    for r in rows:
        lines.append(
            f"{r.level.upper():<7} {r.source[:32]:<32} {r.ats[:16]:<16} "
            f"{r.fetched:>7} {r.matched:>7} {r.new:>4}  {r.note}"
        )
    dead = sum(1 for r in rows if r.level == "dead")
    warn = sum(1 for r in rows if r.level == "warn")
    lines.append("")
    lines.append(
        f"{len(rows)} sources: {dead} dead, {warn} need a look. "
        f"Fetched/Matched/New are from each board's last run."
    )
    return "\n".join(lines)
