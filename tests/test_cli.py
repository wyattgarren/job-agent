from __future__ import annotations

import argparse

import job_agent.cli as cli_module
import job_agent.runner.loop as loop_module
from job_agent.config import Settings
from job_agent.runner.lock import try_acquire_run_lock, release_run_lock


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


def test_cmd_scheduled_run_runs_one_cycle_and_sends_summary(tmp_path, monkeypatch):
    settings = Settings()
    settings.paths.database = str(tmp_path / "scheduled_test.db")
    monkeypatch.setattr(cli_module, "get_settings", lambda: settings)
    monkeypatch.setattr(cli_module, "RUN_LOCK_PATH", tmp_path / "run.lock")
    monkeypatch.setattr(cli_module, "configure_logging", lambda *a, **k: None)
    monkeypatch.setattr(cli_module, "wait_for_internet", lambda **k: True)

    calls = []
    monkeypatch.setattr(
        cli_module, "run_cycle", lambda settings, include_prefill=True: calls.append(include_prefill)
    )
    notified = []
    monkeypatch.setattr(cli_module, "send_notification", lambda settings, text: notified.append(text))

    cli_module.cmd_scheduled_run(argparse.Namespace())

    assert calls == [False]
    assert len(notified) == 1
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
