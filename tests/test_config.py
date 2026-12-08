from __future__ import annotations

from pathlib import Path

from job_agent.config import load_settings


def test_held_sessions_defaults():
    settings = load_settings(Path("/nonexistent-settings.yaml"))
    assert settings.held_sessions.max_concurrent == 2
    assert settings.held_sessions.idle_timeout_minutes == 30.0


def test_held_sessions_loaded_from_yaml(tmp_path):
    config_path = tmp_path / "settings.yaml"
    config_path.write_text("held_sessions:\n  max_concurrent: 5\n  idle_timeout_minutes: 10\n")

    settings = load_settings(config_path)

    assert settings.held_sessions.max_concurrent == 5
    assert settings.held_sessions.idle_timeout_minutes == 10.0


def test_real_settings_yaml_sets_held_sessions():
    from job_agent.config import DEFAULT_SETTINGS_PATH

    settings = load_settings(DEFAULT_SETTINGS_PATH)
    assert settings.held_sessions.max_concurrent == 2
    assert settings.held_sessions.idle_timeout_minutes == 30.0
