from __future__ import annotations

import argparse
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

import job_agent.cli as cli_module
from job_agent.config import Settings
from job_agent.dashboard import routes_runs
from job_agent.dashboard.app import create_app
from job_agent.dashboard.deps import session_dependency
from job_agent.db import get_session, init_db
from job_agent.discover import pipeline as pipeline_module
from job_agent.discover.base import RawJob
from job_agent.discover.source_health import (
    build_source_health,
    configured_sources,
    format_source_health,
    prune_source_runs,
    record_source_run,
)
from job_agent.models import ATSType, SourceRun, SourceRunStatus

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


def _runs(session, source, *specs, ats="greenhouse"):
    """specs are (status, fetched) pairs, oldest first."""
    for i, (status, fetched) in enumerate(specs):
        record_source_run(
            session, NOW - timedelta(hours=12 * (len(specs) - i)), source, ats, status,
            fetched=fetched, matched=min(fetched, 2), new=min(fetched, 1),
            error="HTTPStatusError: 404 Not Found" if status == SourceRunStatus.ERROR else "",
        )


def _by_name(rows):
    return {r.source: r for r in rows}


OK, ERR = SourceRunStatus.OK, SourceRunStatus.ERROR


def test_healthy_board_is_ok(session):
    _runs(session, "GitLab", (OK, 40), (OK, 42))
    row = build_source_health(session, [("GitLab", "greenhouse")])[0]
    assert row.level == "ok"
    assert (row.fetched, row.matched, row.new) == (42, 2, 1)
    assert row.recent_runs == 2 and row.recent_matched == 4


def test_three_errors_in_a_row_is_dead(session):
    _runs(session, "QGenda", (OK, 10), (ERR, 0), (ERR, 0), (ERR, 0))
    row = build_source_health(session, [("QGenda", "greenhouse")])[0]
    assert row.level == "dead"
    assert "failing 3 runs in a row" in row.note
    assert "404" in row.note


def test_three_empty_fetches_in_a_row_is_dead(session):
    _runs(session, "Quiet", (OK, 0), (OK, 0), (OK, 0))
    row = build_source_health(session, [("Quiet", "lever")])[0]
    assert row.level == "dead"
    assert row.note == "0 jobs fetched 3 runs in a row"


def test_one_error_or_empty_fetch_is_only_a_warning(session):
    _runs(session, "Blip", (OK, 5), (ERR, 0))
    _runs(session, "Empty", (OK, 5), (OK, 0))
    rows = _by_name(build_source_health(session, [("Blip", "lever"), ("Empty", "lever")]))
    assert rows["Blip"].level == "warn" and "last run failed" in rows["Blip"].note
    assert rows["Empty"].level == "warn" and rows["Empty"].note == "0 jobs fetched last run"


def test_recovered_board_is_ok_again(session):
    _runs(session, "Back", (ERR, 0), (ERR, 0), (ERR, 0), (OK, 8))
    assert build_source_health(session, [("Back", "lever")])[0].level == "ok"


def test_stale_and_backoff_are_warnings(session):
    record_source_run(session, NOW, "Old", "lever", SourceRunStatus.STALE, fetched=3,
                      error="newest posting is 400 days old")
    record_source_run(session, NOW, "Waiting", "lever", SourceRunStatus.BACKOFF)
    rows = _by_name(build_source_health(session, [("Old", "lever"), ("Waiting", "lever")]))
    assert rows["Old"].level == "warn" and "400 days" in rows["Old"].note
    assert rows["Waiting"].level == "warn" and "backing off" in rows["Waiting"].note


def test_usajobs_empty_search_is_not_flagged(session):
    _runs(session, "USAJobs", (OK, 0), (OK, 0), (OK, 0), ats="usajobs")
    assert build_source_health(session, [("USAJobs", "usajobs")])[0].level == "ok"


def test_unrun_board_shows_no_data_and_removed_boards_are_hidden(session):
    _runs(session, "Removed", (ERR, 0), (ERR, 0), (ERR, 0))
    rows = build_source_health(session, [("NewBoard", "ashby")])
    assert [(r.source, r.level) for r in rows] == [("NewBoard", "none")]


def test_rows_sort_worst_first(session):
    _runs(session, "A-ok", (OK, 5))
    _runs(session, "B-dead", (ERR, 0), (ERR, 0), (ERR, 0))
    _runs(session, "C-warn", (ERR, 0))
    names = [r.source for r in build_source_health(
        session, [("A-ok", "lever"), ("B-dead", "lever"), ("C-warn", "lever"), ("D-new", "lever")]
    )]
    assert names == ["B-dead", "C-warn", "D-new", "A-ok"]


def test_prune_drops_rows_older_than_keep_days(session):
    record_source_run(session, NOW - timedelta(days=61), "X", "lever", OK)
    record_source_run(session, NOW - timedelta(days=1), "X", "lever", OK)
    prune_source_runs(session, NOW)
    assert len(session.exec(select(SourceRun)).all()) == 1


def test_configured_sources_names_like_run_discovery():
    cfg = {"sources": [{"name": "GitLab", "ats": "greenhouse"}, {"board_token": "acme", "ats": "lever"}]}
    assert configured_sources(cfg) == [("GitLab", "greenhouse"), ("acme", "lever")]


def test_format_source_health_summarizes(session):
    _runs(session, "QGenda", (ERR, 0), (ERR, 0), (ERR, 0))
    text = format_source_health(build_source_health(session, [("QGenda", "greenhouse")]))
    assert "DEAD" in text and "QGenda" in text
    assert "1 sources: 1 dead, 0 need a look" in text


# --- recorded by run_discovery ------------------------------------------------


class _Fetcher:
    def __init__(self, result):
        self._result = result

    def fetch_jobs(self, source_cfg):
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


def _raw(suffix):
    return RawJob(
        external_id=suffix, ats_type=ATSType.GREENHOUSE, company="GitLab",
        title="IT Support Technician" if suffix == "1" else "Senior Manager",
        url=f"https://boards.greenhouse.io/gitlab/jobs/{suffix}", location="Remote", remote=True,
        description_raw="Support internal IT.",
    )


def _discover(session, monkeypatch, results: dict):
    pipeline_module.reset_backoff()
    monkeypatch.setattr(
        pipeline_module, "FETCHERS",
        {ATSType.GREENHOUSE: lambda: _Fetcher(results.pop(next(iter(results))))},
    )
    monkeypatch.setattr(
        pipeline_module, "load_sources",
        lambda: {"sources": [{"ats": "greenhouse", "name": n, "keywords": ["support"]} for n in names]},
    )
    names = list(results)
    pipeline_module.run_discovery(session, Settings(rate_limit_seconds=0))
    return {r.source: r for r in session.exec(select(SourceRun)).all()}


def test_run_discovery_records_counts_and_errors_per_board(session, monkeypatch):
    rows = _discover(session, monkeypatch, {
        "GitLab": [_raw("1"), _raw("2")],
        "QGenda": RuntimeError("Client error '404 Not Found'\nFor more information check docs"),
    })
    assert rows["GitLab"].status == OK
    assert (rows["GitLab"].fetched, rows["GitLab"].matched, rows["GitLab"].new) == (2, 1, 1)
    assert rows["QGenda"].status == ERR
    assert rows["QGenda"].error == "RuntimeError: Client error '404 Not Found'"
    assert rows["GitLab"].run_started_at == rows["QGenda"].run_started_at
    pipeline_module.reset_backoff()


def test_run_discovery_records_backed_off_board(session, monkeypatch):
    pipeline_module.reset_backoff()
    pipeline_module._record_failure("Sleepy")
    monkeypatch.setattr(pipeline_module, "reset_backoff", lambda: None)
    rows = _discover(session, monkeypatch, {"Sleepy": [_raw("1")]})
    assert rows["Sleepy"].status == SourceRunStatus.BACKOFF
    pipeline_module._source_backoff.clear()


# --- dashboard and CLI --------------------------------------------------------


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    init_db(db_path)
    monkeypatch.setattr(
        routes_runs, "load_sources",
        lambda: {"sources": [{"name": "QGenda", "ats": "greenhouse"}, {"name": "GitLab", "ats": "greenhouse"}]},
    )

    def override_session():
        with get_session(db_path) as session:
            yield session

    app = create_app()
    app.dependency_overrides[session_dependency] = override_session
    with TestClient(app) as test_client:
        yield test_client, db_path


def test_sources_page_flags_dead_board(client):
    test_client, db_path = client
    with get_session(db_path) as session:
        _runs(session, "QGenda", (ERR, 0), (ERR, 0), (ERR, 0))
        _runs(session, "GitLab", (OK, 40))
    response = test_client.get("/sources")
    assert response.status_code == 200
    assert "1 dead, 0 need a look" in response.text
    assert "run-pill-failed" in response.text
    assert response.text.index("QGenda") < response.text.index("GitLab")


def test_runs_page_links_to_sources_with_problem_count(client):
    test_client, db_path = client
    with get_session(db_path) as session:
        _runs(session, "QGenda", (ERR, 0))
    response = test_client.get("/runs")
    assert 'href="/sources"' in response.text
    assert "1 source needs a look" in response.text


def test_cli_sources_prints_table(tmp_path, monkeypatch, capsys):
    settings = Settings()
    settings.paths.database = str(tmp_path / "cli.db")
    monkeypatch.setattr(cli_module, "get_settings", lambda: settings)
    monkeypatch.setattr(cli_module, "load_sources", lambda: {"sources": [{"name": "GitLab", "ats": "greenhouse"}]})
    cli_module.cmd_sources(argparse.Namespace(runs=5))
    out = capsys.readouterr().out
    assert "GitLab" in out and "no runs recorded yet" in out


def test_parser_has_sources_command():
    args = cli_module.build_parser().parse_args(["sources", "--runs", "3"])
    assert args.func is cli_module.cmd_sources and args.runs == 3
