from __future__ import annotations

import argparse

import job_agent.cli as cli_module
import job_agent.runner.loop as loop_module
from job_agent.config import Settings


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

    args = argparse.Namespace(hours=1 / 3600)

    cli_module.cmd_run(args)  # must not raise
