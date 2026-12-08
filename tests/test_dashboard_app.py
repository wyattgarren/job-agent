from __future__ import annotations

from fastapi.testclient import TestClient

import job_agent.dashboard.app as app_module


def test_lifespan_shutdown_closes_all_held_sessions(monkeypatch):
    calls = []
    monkeypatch.setattr(app_module, "close_all_held_sessions", lambda: calls.append(1))

    app = app_module.create_app()
    with TestClient(app):
        assert calls == []

    assert calls == [1]
