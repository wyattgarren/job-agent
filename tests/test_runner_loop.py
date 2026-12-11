from __future__ import annotations

import time

import job_agent.runner.loop as loop_module
import job_agent.tailor.pipeline as tailor_pipeline_module
from job_agent.config import Settings
from job_agent.db import get_session, init_db
from job_agent.models import ATSType, Job, JobState, RunLog


def test_run_cycle_calls_all_stages_in_order(tmp_path, monkeypatch):
    db_path = tmp_path / "cycle_test.db"
    init_db(db_path)
    calls = []
    monkeypatch.setattr(loop_module, "run_discovery", lambda s, settings: calls.append("discover") or [])
    monkeypatch.setattr(
        loop_module, "score_pending_jobs", lambda s, settings: calls.append("score") or []
    )
    monkeypatch.setattr(
        loop_module, "tailor_scored_jobs", lambda s, settings: calls.append("tailor") or []
    )
    monkeypatch.setattr(
        loop_module,
        "prefill_tailored_jobs",
        lambda s, settings, headless=True: calls.append("prefill") or [],
    )
    settings = Settings()
    settings.paths.database = str(db_path)

    loop_module.run_cycle(settings)

    assert calls == ["discover", "score", "tailor", "prefill"]


def test_run_cycle_include_prefill_false_skips_prefill_stage(tmp_path, monkeypatch):
    db_path = tmp_path / "cycle_test.db"
    init_db(db_path)
    calls = []
    monkeypatch.setattr(loop_module, "run_discovery", lambda s, settings: calls.append("discover") or [])
    monkeypatch.setattr(loop_module, "score_pending_jobs", lambda s, settings: calls.append("score") or [])
    monkeypatch.setattr(loop_module, "tailor_scored_jobs", lambda s, settings: calls.append("tailor") or [])
    monkeypatch.setattr(
        loop_module, "prefill_tailored_jobs",
        lambda s, settings, headless=True: calls.append("prefill") or [],
    )
    settings = Settings()
    settings.paths.database = str(db_path)

    loop_module.run_cycle(settings, include_prefill=False)

    assert calls == ["discover", "score", "tailor"]


def test_run_cycle_opens_its_own_session_per_call(tmp_path, monkeypatch):
    # Regression test: run_cycle must never be handed a Session created on
    # a different thread (that's what deadlocked the real autonomous run --
    # a shared SQLite connection used across the main thread and
    # APScheduler's worker thread). Verify it opens a fresh one internally.
    db_path = tmp_path / "cycle_session_test.db"
    init_db(db_path)
    seen_sessions = []

    def fake_get_session(path):
        from job_agent.db import get_session as real_get_session

        ctx = real_get_session(path)
        seen_sessions.append(ctx)
        return ctx

    monkeypatch.setattr(loop_module, "get_session", fake_get_session)
    monkeypatch.setattr(loop_module, "run_discovery", lambda s, settings: [])
    monkeypatch.setattr(loop_module, "score_pending_jobs", lambda s, settings: [])
    monkeypatch.setattr(loop_module, "tailor_scored_jobs", lambda s, settings: [])
    monkeypatch.setattr(loop_module, "prefill_tailored_jobs", lambda s, settings, headless=True: [])
    settings = Settings()
    settings.paths.database = str(db_path)

    loop_module.run_cycle(settings)
    loop_module.run_cycle(settings)

    assert len(seen_sessions) == 2  # a fresh session per call, never reused


def test_run_cycle_one_stage_failing_does_not_block_others(tmp_path, monkeypatch):
    db_path = tmp_path / "cycle_fail_test.db"
    init_db(db_path)
    calls = []

    def failing_discover(s, settings):
        calls.append("discover")
        raise RuntimeError("network down")

    monkeypatch.setattr(loop_module, "run_discovery", failing_discover)
    monkeypatch.setattr(
        loop_module, "score_pending_jobs", lambda s, settings: calls.append("score") or []
    )
    monkeypatch.setattr(
        loop_module, "tailor_scored_jobs", lambda s, settings: calls.append("tailor") or []
    )
    monkeypatch.setattr(
        loop_module,
        "prefill_tailored_jobs",
        lambda s, settings, headless=True: calls.append("prefill") or [],
    )
    settings = Settings()
    settings.paths.database = str(db_path)

    results = loop_module.run_cycle(settings)  # must not raise

    assert calls == ["discover", "score", "tailor", "prefill"]
    # Counts for stages that worked, the error text for the one that didn't.
    assert results == {"discover": "network down", "score": 0, "tailor": 0, "prefill": 0}


def test_run_for_duration_runs_multiple_cycles_even_when_one_overruns(session, monkeypatch):
    """Regression test: a real hour-long run showed that once run_cycle()
    took longer than cycle_seconds, APScheduler's BackgroundScheduler
    silently stopped firing it again for the rest of the run, with no
    error. This asserts repeated execution directly, not just "at least
    once" -- the old scheduler-based implementation could pass a weaker
    assertion despite having this bug."""
    cycle_calls = []

    def slow_then_fast_cycle(settings, include_prefill=True):
        cycle_calls.append(1)
        if len(cycle_calls) == 1:
            time.sleep(0.3)  # first cycle overruns the 0.1s interval

    monkeypatch.setattr(loop_module, "run_cycle", slow_then_fast_cycle)
    monkeypatch.setattr(loop_module, "send_notification", lambda settings, text: None)
    settings = Settings()

    loop_module.run_for_duration(session, settings, hours=1 / 3600, cycle_seconds=0.1)

    assert len(cycle_calls) >= 3


def test_run_for_duration_runs_at_least_one_cycle_and_builds_summary(session, monkeypatch):
    cycle_calls = []
    monkeypatch.setattr(loop_module, "run_cycle", lambda settings, include_prefill=True: cycle_calls.append(1))

    notified = {}
    monkeypatch.setattr(
        loop_module, "send_notification", lambda settings, text: notified.setdefault("text", text)
    )
    settings = Settings()

    run_log = loop_module.run_for_duration(session, settings, hours=1 / 3600, cycle_seconds=1)

    assert isinstance(run_log, RunLog)
    assert run_log.ended_at is not None
    assert run_log.summary_text.endswith("expired.")
    assert notified["text"] == run_log.summary_text
    assert len(cycle_calls) >= 1


def test_crash_safety_resumes_from_db_state_across_separate_sessions(monkeypatch, tmp_path):
    """Simulates a process crash: stage 1 runs in one session/process,
    the process "dies" (session just closes), and a fresh session/process
    picks the job up purely from its persisted JobState -- no in-memory
    checkpoint of any kind is required."""
    db_path = tmp_path / "crash_test.db"
    init_db(db_path)

    with get_session(db_path) as session1:
        job = Job(
            ats_type=ATSType.GREENHOUSE,
            company="GitLab",
            title="IT Support Technician",
            url="https://boards.greenhouse.io/gitlab/jobs/1",
            description_raw="desc",
            state=JobState.SCORED,
            score=80,
        )
        session1.add(job)
        session1.commit()
        job_id = job.id
    # session1 is gone now -- simulating the crash.

    from job_agent.tailor.tailor import TailorResult
    from job_agent.tailor.validator import ValidationReport

    good_content = {
        "summary": "s", "skills": [], "experience": [], "cover_letter": "c",
    }
    monkeypatch.setattr(
        tailor_pipeline_module,
        "tailor_with_retry",
        lambda *a, **k: TailorResult(content=good_content, report=ValidationReport(passed=True), attempts=1),
    )
    monkeypatch.setattr(tailor_pipeline_module, "get_llm_client", lambda settings: object())
    monkeypatch.setattr(
        tailor_pipeline_module,
        "load_master_resume",
        lambda: {"contact": {"name": "Wyatt Garren"}, "experience": []},
    )

    settings = Settings()
    settings.paths.output_dir = str(tmp_path / "output")

    with get_session(db_path) as session2:  # a fresh session, as a restarted process would open
        tailored = tailor_pipeline_module.tailor_scored_jobs(session2, settings)
        assert len(tailored) == 1
        assert tailored[0].id == job_id
        assert tailored[0].state == JobState.TAILORED
