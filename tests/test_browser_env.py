from __future__ import annotations

from job_agent.apply.browser_env import launch_env


def test_launch_env_strips_every_dyld_key(monkeypatch):
    monkeypatch.setenv("DYLD_LIBRARY_PATH", "/usr/local/lib:/opt/homebrew/lib")
    monkeypatch.setenv("DYLD_INSERT_LIBRARIES", "/some/evil.dylib")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    env = launch_env()

    assert not any(k.startswith("DYLD_") for k in env)
    assert env["PATH"] == "/usr/bin:/bin"


def test_launch_env_unaffected_when_no_dyld_vars_set(monkeypatch):
    monkeypatch.delenv("DYLD_LIBRARY_PATH", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    env = launch_env()

    assert not any(k.startswith("DYLD_") for k in env)
    assert env["PATH"] == "/usr/bin:/bin"
