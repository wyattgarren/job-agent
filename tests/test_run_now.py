from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from job_agent.dashboard.app import create_app
from job_agent.dashboard.deps import session_dependency
from job_agent.db import get_session, init_db
from job_agent.runner import lock as lock_module
from job_agent.runner import run_now
from job_agent.runner.lock import run_lock
from job_agent.scheduling.launchd import InstallError


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    lock_path = tmp_path / "run.lock"
    monkeypatch.setattr(lock_module, "RUN_LOCK_PATH", lock_path)
    calls = {"kickstart": 0, "spawn": 0}

    def fake_kickstart(label, restart=False):
        calls["kickstart"] += 1

    def fake_spawn():
        calls["spawn"] += 1

    monkeypatch.setattr(run_now, "kickstart", fake_kickstart)
    monkeypatch.setattr(run_now, "_spawn_directly", fake_spawn)
    run_now.reset_for_tests()
    yield lock_path, calls
    run_now.reset_for_tests()


@pytest.fixture
def client(tmp_path):
    db_path = tmp_path / "test.db"
    init_db(db_path)

    def override_session():
        with get_session(db_path) as session:
            yield session

    app = create_app()
    app.dependency_overrides[session_dependency] = override_session
    with TestClient(app) as test_client:
        yield test_client


def test_start_kicks_off_the_scheduled_agent(isolated):
    _, calls = isolated
    result = run_now.start_run_now()
    assert result.started
    assert calls == {"kickstart": 1, "spawn": 0}


def test_start_falls_back_to_spawning_when_agent_not_installed(isolated, monkeypatch):
    _, calls = isolated

    def not_loaded(label, restart=False):
        raise InstallError("not loaded")

    monkeypatch.setattr(run_now, "kickstart", not_loaded)
    assert run_now.start_run_now().started
    assert calls["spawn"] == 1


def test_start_refused_while_another_run_holds_the_lock(isolated):
    lock_path, calls = isolated
    with run_lock(lock_path) as acquired:
        assert acquired
        assert run_now.run_in_progress()
        result = run_now.start_run_now()
    assert result.outcome == "busy"
    assert calls["kickstart"] == 0
    assert not run_now.run_in_progress()


def test_second_click_right_after_start_is_refused(isolated):
    _, calls = isolated
    assert run_now.start_run_now().started
    # The run hasn't taken the lock yet, but a double click still mustn't start two.
    assert run_now.start_run_now().outcome == "busy"
    assert calls["kickstart"] == 1


def test_spawn_failure_reports_error(isolated, monkeypatch):
    def not_loaded(label, restart=False):
        raise InstallError("not loaded")

    def broken_spawn():
        raise OSError("no python")

    monkeypatch.setattr(run_now, "kickstart", not_loaded)
    monkeypatch.setattr(run_now, "_spawn_directly", broken_spawn)
    result = run_now.start_run_now()
    assert result.outcome == "error"
    # A failed start doesn't block a retry.
    monkeypatch.setattr(run_now, "_spawn_directly", lambda: None)
    assert run_now.start_run_now().started


def test_run_now_button_on_runs_page(client):
    response = client.get("/runs")
    assert 'action="/runs/start"' in response.text
    assert "Run now" in response.text
    assert "disabled" not in response.text.split('action="/runs/start"')[1].split("</form>")[0]


def test_run_now_button_disabled_while_running(client, isolated):
    lock_path, _ = isolated
    with run_lock(lock_path):
        page = client.get("/runs").text
        card = client.get("/runs/status-card").text
    assert "Run in progress" in page
    assert "Running&hellip;" in card
    # Page refreshes itself while the run is going.
    assert 'window.location.assign("/runs")' in page


def test_post_start_redirects_with_notice(client, isolated):
    _, calls = isolated
    response = client.post("/runs/start", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/runs?run=started"
    page = client.get("/runs?run=started").text
    assert "Run started" in page
    assert 'window.location.assign("/runs")' in page
    assert calls["kickstart"] == 1


def test_post_start_while_busy_shows_busy_notice(client, isolated):
    lock_path, calls = isolated
    with run_lock(lock_path):
        response = client.post("/runs/start", follow_redirects=False)
    assert response.headers["location"] == "/runs?run=busy"
    assert "already in progress" in client.get("/runs?run=busy").text
    assert calls["kickstart"] == 0


def test_status_card_has_run_now_button(client):
    card = client.get("/runs/status-card").text
    assert 'action="/runs/start"' in card
    assert "Run now" in card


def test_unknown_notice_key_is_ignored(client):
    page = client.get("/runs?run=<script>").text
    assert 'class="run-notice"' not in page


def test_run_in_progress_never_takes_the_lock(isolated, monkeypatch):
    lock_path, _ = isolated

    def forbidden(*args, **kwargs):
        raise AssertionError("run_in_progress must not acquire the run lock")

    monkeypatch.setattr(lock_module, "try_acquire_run_lock", forbidden)
    monkeypatch.setattr(lock_module.fcntl, "flock", forbidden)
    assert not run_now.run_in_progress()
    # Look as if this process holds the lock, without taking it.
    monkeypatch.setattr(lock_module, "_held_paths", {lock_path.resolve()})
    lock_path.write_text(str(os.getpid()))
    assert run_now.run_in_progress()


def test_pid_left_by_a_dead_process_is_not_a_run(isolated):
    lock_path, _ = isolated
    lock_path.write_text("999999999")
    assert not run_now.run_in_progress()
