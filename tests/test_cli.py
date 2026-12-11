from __future__ import annotations

import argparse

import job_agent.cli as cli_module
import job_agent.runner.loop as loop_module
from job_agent.config import Settings
from job_agent.db import get_session
from job_agent.models import ScheduledRun, ScheduledRunStatus
from job_agent.runner.lock import release_run_lock, try_acquire_run_lock


def _scheduled_runs(settings) -> list[ScheduledRun]:
    from sqlmodel import select

    with get_session(settings.database_path) as session:
        return list(session.exec(select(ScheduledRun).order_by(ScheduledRun.id)).all())


def test_cmd_run_does_not_crash_after_session_closes(tmp_path, monkeypatch):
    """Regression test: cmd_run used to access run_log.summary_text after
    its own `with get_session(...)` block had already closed the session,
    raising DetachedInstanceError -- only ever surfaced by a real `run
    --hours N` invocation actually completing, never by the unit tests
    for run_for_duration() alone (which keep the session open)."""
    db_path = tmp_path / "cli_run_test.db"
    settings = Settings()
    settings.paths.database = str(db_path)

    monkeypatch.setattr(cli_module, "get_settings", lambda: settings)
    monkeypatch.setattr(loop_module, "run_discovery", lambda s, settings: [])
    monkeypatch.setattr(loop_module, "score_pending_jobs", lambda s, settings: [])
    monkeypatch.setattr(loop_module, "tailor_scored_jobs", lambda s, settings: [])
    monkeypatch.setattr(loop_module, "prefill_tailored_jobs", lambda s, settings, headless=True: [])
    monkeypatch.setattr(loop_module, "send_notification", lambda settings, text: None)
    monkeypatch.setattr(cli_module, "RUN_LOCK_PATH", tmp_path / "run.lock")

    args = argparse.Namespace(hours=1 / 3600, no_prefill=False)

    cli_module.cmd_run(args)  # must not raise


def test_cmd_run_skips_when_lock_already_held(tmp_path, monkeypatch):
    settings = Settings()
    settings.paths.database = str(tmp_path / "cli_run_test.db")
    monkeypatch.setattr(cli_module, "get_settings", lambda: settings)
    monkeypatch.setattr(cli_module, "RUN_LOCK_PATH", tmp_path / "run.lock")

    called = []
    monkeypatch.setattr(cli_module, "run_for_duration", lambda *a, **k: called.append(1))

    held_fd = try_acquire_run_lock(tmp_path / "run.lock")
    try:
        cli_module.cmd_run(argparse.Namespace(hours=1 / 3600, no_prefill=False))
    finally:
        release_run_lock(held_fd)

    assert called == []


def test_cmd_run_passes_no_prefill_through_to_run_for_duration(tmp_path, monkeypatch):
    settings = Settings()
    settings.paths.database = str(tmp_path / "cli_run_test.db")
    monkeypatch.setattr(cli_module, "get_settings", lambda: settings)
    monkeypatch.setattr(cli_module, "RUN_LOCK_PATH", tmp_path / "run.lock")

    captured = {}

    def fake_run_for_duration(session, settings, hours, include_prefill=True):
        captured["include_prefill"] = include_prefill

    monkeypatch.setattr(cli_module, "run_for_duration", fake_run_for_duration)

    cli_module.cmd_run(argparse.Namespace(hours=1 / 3600, no_prefill=True))

    assert captured["include_prefill"] is False


def test_cmd_scheduled_run_skips_when_lock_already_held(tmp_path, monkeypatch):
    settings = Settings()
    settings.paths.database = str(tmp_path / "scheduled_test.db")
    monkeypatch.setattr(cli_module, "get_settings", lambda: settings)
    monkeypatch.setattr(cli_module, "RUN_LOCK_PATH", tmp_path / "run.lock")
    monkeypatch.setattr(cli_module, "configure_logging", lambda *a, **k: None)

    called = []
    monkeypatch.setattr(cli_module, "run_cycle", lambda *a, **k: called.append(1))
    notified = []
    monkeypatch.setattr(cli_module, "send_notification", lambda settings, text: notified.append(text))

    held_fd = try_acquire_run_lock(tmp_path / "run.lock")
    try:
        cli_module.cmd_scheduled_run(argparse.Namespace())
    finally:
        release_run_lock(held_fd)

    assert called == []
    assert notified == []
    runs = _scheduled_runs(settings)
    assert [(r.status, r.detail) for r in runs] == [
        (ScheduledRunStatus.SKIPPED, "another run was already in progress")
    ]


def test_cmd_scheduled_run_skips_and_notifies_when_offline(tmp_path, monkeypatch):
    settings = Settings()
    settings.paths.database = str(tmp_path / "scheduled_test.db")
    monkeypatch.setattr(cli_module, "get_settings", lambda: settings)
    monkeypatch.setattr(cli_module, "RUN_LOCK_PATH", tmp_path / "run.lock")
    monkeypatch.setattr(cli_module, "configure_logging", lambda *a, **k: None)
    monkeypatch.setattr(cli_module, "wait_for_internet", lambda **k: False)

    called = []
    monkeypatch.setattr(cli_module, "run_cycle", lambda *a, **k: called.append(1))
    notified = []
    monkeypatch.setattr(cli_module, "send_notification", lambda settings, text: notified.append(text))

    cli_module.cmd_scheduled_run(argparse.Namespace())

    assert called == []
    assert notified == ["skipped: no internet"]
    runs = _scheduled_runs(settings)
    assert [(r.status, r.detail) for r in runs] == [(ScheduledRunStatus.SKIPPED, "no internet")]


class _FakeLLMClient:
    """Tracks every complete() call; each entry in `behaviors` is either
    an exception instance to raise or a plain value to return."""

    def __init__(self, *behaviors):
        self._behaviors = list(behaviors)
        self.calls = 0

    def complete(self, prompt, *, timeout_s=120, **kwargs):
        self.calls += 1
        behavior = self._behaviors.pop(0)
        if isinstance(behavior, Exception):
            raise behavior
        return behavior


def test_cmd_scheduled_run_runs_one_cycle_and_sends_summary(tmp_path, monkeypatch):
    settings = Settings()
    settings.paths.database = str(tmp_path / "scheduled_test.db")
    monkeypatch.setattr(cli_module, "get_settings", lambda: settings)
    monkeypatch.setattr(cli_module, "RUN_LOCK_PATH", tmp_path / "run.lock")
    monkeypatch.setattr(cli_module, "configure_logging", lambda *a, **k: None)
    monkeypatch.setattr(cli_module, "wait_for_internet", lambda **k: True)
    monkeypatch.setattr(cli_module, "get_llm_client", lambda settings: _FakeLLMClient("OK"))
    monkeypatch.setattr(cli_module.time, "sleep", lambda s: None)

    calls = []
    monkeypatch.setattr(
        cli_module, "run_cycle", lambda settings, include_prefill=True: calls.append(include_prefill)
    )
    notified = []
    monkeypatch.setattr(cli_module, "send_notification", lambda settings, text: notified.append(text))

    cli_module.cmd_scheduled_run(argparse.Namespace())

    assert calls == [False]
    assert len(notified) == 1
    runs = _scheduled_runs(settings)
    assert len(runs) == 1
    assert runs[0].status == ScheduledRunStatus.SUCCESS
    assert runs[0].ended_at is not None
    assert runs[0].summary_text == notified[0]


def _setup_healthy_scheduled_run(tmp_path, monkeypatch, run_cycle_fn):
    settings = Settings()
    settings.paths.database = str(tmp_path / "scheduled_test.db")
    monkeypatch.setattr(cli_module, "get_settings", lambda: settings)
    monkeypatch.setattr(cli_module, "RUN_LOCK_PATH", tmp_path / "run.lock")
    monkeypatch.setattr(cli_module, "configure_logging", lambda *a, **k: None)
    monkeypatch.setattr(cli_module, "wait_for_internet", lambda **k: True)
    monkeypatch.setattr(cli_module, "get_llm_client", lambda settings: _FakeLLMClient("OK"))
    monkeypatch.setattr(cli_module.time, "sleep", lambda s: None)
    monkeypatch.setattr(cli_module, "send_notification", lambda settings, text: None)
    monkeypatch.setattr(cli_module, "run_cycle", run_cycle_fn)
    return settings


def test_cmd_scheduled_run_records_stage_counts(tmp_path, monkeypatch):
    settings = _setup_healthy_scheduled_run(
        tmp_path, monkeypatch,
        lambda settings, include_prefill=True: {"discover": 12, "score": 8, "tailor": 3},
    )
    cli_module.cmd_scheduled_run(argparse.Namespace())

    (run,) = _scheduled_runs(settings)
    assert run.status == ScheduledRunStatus.SUCCESS
    assert (run.discovered, run.scored, run.tailored) == (12, 8, 3)


def test_cmd_scheduled_run_records_partial_when_a_stage_fails(tmp_path, monkeypatch):
    settings = _setup_healthy_scheduled_run(
        tmp_path, monkeypatch,
        lambda settings, include_prefill=True: {"discover": 5, "score": "LLM timed out", "tailor": 0},
    )
    cli_module.cmd_scheduled_run(argparse.Namespace())

    (run,) = _scheduled_runs(settings)
    assert run.status == ScheduledRunStatus.PARTIAL
    assert run.detail == "score failed: LLM timed out"
    assert run.discovered == 5


def test_cmd_scheduled_run_records_crash_as_failed_and_reraises(tmp_path, monkeypatch):
    def boom(settings, include_prefill=True):
        raise RuntimeError("disk full")

    settings = _setup_healthy_scheduled_run(tmp_path, monkeypatch, boom)
    try:
        cli_module.cmd_scheduled_run(argparse.Namespace())
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected the crash to propagate")

    (run,) = _scheduled_runs(settings)
    assert run.status == ScheduledRunStatus.FAILED
    assert run.detail == "crashed: disk full"


def test_cmd_scheduled_run_skips_and_alerts_when_claude_health_check_fails(tmp_path, monkeypatch):
    from job_agent.llm.base import LLMError

    settings = Settings()
    settings.paths.database = str(tmp_path / "scheduled_test.db")
    monkeypatch.setattr(cli_module, "get_settings", lambda: settings)
    monkeypatch.setattr(cli_module, "RUN_LOCK_PATH", tmp_path / "run.lock")
    monkeypatch.setattr(cli_module, "configure_logging", lambda *a, **k: None)
    monkeypatch.setattr(cli_module, "wait_for_internet", lambda **k: True)

    fake_client = _FakeLLMClient(LLMError("not logged in"), LLMError("not logged in"))
    monkeypatch.setattr(cli_module, "get_llm_client", lambda settings: fake_client)
    sleeps = []
    monkeypatch.setattr(cli_module.time, "sleep", lambda s: sleeps.append(s))

    run_cycle_calls = []
    monkeypatch.setattr(cli_module, "run_cycle", lambda *a, **k: run_cycle_calls.append(1))
    notified = []
    monkeypatch.setattr(cli_module, "send_notification", lambda settings, text: notified.append(text))

    cli_module.cmd_scheduled_run(argparse.Namespace())

    assert fake_client.calls == 2  # one retry, then gave up
    assert sleeps == [15]
    assert run_cycle_calls == []
    # No job work happened, but the failed run is on record for the dashboard.
    runs = _scheduled_runs(settings)
    assert [(r.status, r.detail) for r in runs] == [
        (ScheduledRunStatus.FAILED, "claude CLI not working (check login)")
    ]
    assert notified == ["scheduled run failed: claude CLI not working (check login)"]


def test_cmd_scheduled_run_proceeds_after_one_failed_health_check_attempt(tmp_path, monkeypatch):
    from job_agent.llm.base import LLMError

    settings = Settings()
    settings.paths.database = str(tmp_path / "scheduled_test.db")
    monkeypatch.setattr(cli_module, "get_settings", lambda: settings)
    monkeypatch.setattr(cli_module, "RUN_LOCK_PATH", tmp_path / "run.lock")
    monkeypatch.setattr(cli_module, "configure_logging", lambda *a, **k: None)
    monkeypatch.setattr(cli_module, "wait_for_internet", lambda **k: True)

    fake_client = _FakeLLMClient(LLMError("still starting up"), "OK")
    monkeypatch.setattr(cli_module, "get_llm_client", lambda settings: fake_client)
    sleeps = []
    monkeypatch.setattr(cli_module.time, "sleep", lambda s: sleeps.append(s))

    run_cycle_calls = []
    monkeypatch.setattr(
        cli_module, "run_cycle", lambda settings, include_prefill=True: run_cycle_calls.append(include_prefill)
    )
    notified = []
    monkeypatch.setattr(cli_module, "send_notification", lambda settings, text: notified.append(text))

    cli_module.cmd_scheduled_run(argparse.Namespace())

    assert fake_client.calls == 2  # failed once, retried once, succeeded
    assert sleeps == [15]
    assert run_cycle_calls == [False]
    assert len(notified) == 1
    assert notified[0] != "scheduled run failed: claude CLI not working (check login)"
    assert "new jobs ready" in notified[0]


def test_build_parser_exposes_scheduled_run_and_schedule_subcommands():
    parser = cli_module.build_parser()

    args = parser.parse_args(["scheduled-run"])
    assert args.func is cli_module.cmd_scheduled_run

    args = parser.parse_args(["schedule", "install"])
    assert args.func is cli_module.cmd_schedule_install

    args = parser.parse_args(["schedule", "uninstall"])
    assert args.func is cli_module.cmd_schedule_uninstall

    args = parser.parse_args(["schedule", "status"])
    assert args.func is cli_module.cmd_schedule_status

    args = parser.parse_args(["schedule", "install-dashboard"])
    assert args.func is cli_module.cmd_schedule_install_dashboard

    args = parser.parse_args(["schedule", "uninstall-dashboard"])
    assert args.func is cli_module.cmd_schedule_uninstall_dashboard

    args = parser.parse_args(["run", "--hours", "1", "--no-prefill"])
    assert args.no_prefill is True


def test_cmd_schedule_install_calls_launchd_install(monkeypatch):
    settings = Settings()
    monkeypatch.setattr(cli_module, "get_settings", lambda: settings)
    captured = {}
    monkeypatch.setattr(cli_module, "render_scheduled_plist", lambda s: "<xml>fake</xml>")
    monkeypatch.setattr(
        cli_module, "install", lambda label, xml: captured.update(label=label, xml=xml)
    )

    cli_module.cmd_schedule_install(argparse.Namespace())

    assert captured["label"] == cli_module.SCHEDULED_LABEL
    assert captured["xml"] == "<xml>fake</xml>"


def test_cmd_schedule_install_dashboard_calls_launchd_install(monkeypatch):
    settings = Settings()
    monkeypatch.setattr(cli_module, "get_settings", lambda: settings)
    captured = {}
    monkeypatch.setattr(cli_module, "render_dashboard_plist", lambda s: "<xml>fake-dash</xml>")
    monkeypatch.setattr(
        cli_module, "install", lambda label, xml: captured.update(label=label, xml=xml)
    )

    cli_module.cmd_schedule_install_dashboard(argparse.Namespace())

    assert captured["label"] == cli_module.DASHBOARD_LABEL
    assert captured["xml"] == "<xml>fake-dash</xml>"


def test_cmd_gaps_prints_ranked_report(tmp_path, monkeypatch, capsys):
    import json

    from job_agent.db import get_session, init_db
    from job_agent.models import ATSType, Job, JobState, ScoreDetail

    settings = Settings()
    settings.paths.database = str(tmp_path / "gaps.db")
    init_db(settings.database_path)
    with get_session(settings.database_path) as session:
        job = Job(ats_type=ATSType.GREENHOUSE, company="Acme", title="Network Admin",
                  url="https://example.com/1", state=JobState.REJECTED,
                  score_reason="Rejected: score 20 below stretch threshold 40")
        session.add(job)
        session.commit()
        session.add(ScoreDetail(job_id=job.id, details_json=json.dumps({"required_certifications": ["CCNA"]})))
        session.commit()

    monkeypatch.setattr(cli_module, "get_settings", lambda: settings)
    monkeypatch.setattr(cli_module, "load_master_resume", lambda: {})

    cli_module.cmd_gaps(argparse.Namespace(days=None, limit=15))

    assert "1. Cisco CCNA -- 1 job(s), 100%" in capsys.readouterr().out


def test_build_parser_exposes_gaps_subcommand():
    args = cli_module.build_parser().parse_args(["gaps", "--days", "30", "--limit", "5"])
    assert args.func is cli_module.cmd_gaps
    assert (args.days, args.limit) == (30, 5)
