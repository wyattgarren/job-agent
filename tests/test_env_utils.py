from __future__ import annotations

from job_agent.env_utils import launch_env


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


def test_launch_env_strips_session_identity_but_keeps_auth_and_config(monkeypatch):
    # Session-identity vars -- these belong to whichever outer process
    # (e.g. a Claude Code session) happens to be running job_agent code,
    # and must never leak into the nested `claude` CLI subprocess.
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "abc123")
    monkeypatch.setenv("CLAUDE_CODE_CHILD_SESSION", "1")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "/tmp/sock")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "secret-token")
    monkeypatch.setenv("CLAUDE_PID", "4242")
    monkeypatch.setenv("CLAUDE_EFFORT", "high")
    monkeypatch.setenv("AI_AGENT", "1")
    # Auth/config vars -- the claude CLI needs these to authenticate at
    # all, so they must survive the strip.
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-token")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/home/user/.claude")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")

    env = launch_env()

    for stripped in (
        "CLAUDECODE",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CODE_CHILD_SESSION",
        "CLAUDE_CODE_MESSAGING_SOCKET",
        "CLAUDE_CODE_MESSAGING_TOKEN",
        "CLAUDE_PID",
        "CLAUDE_EFFORT",
        "AI_AGENT",
    ):
        assert stripped not in env, stripped

    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-token"
    assert env["CLAUDE_CONFIG_DIR"] == "/home/user/.claude"
    assert env["ANTHROPIC_API_KEY"] == "sk-ant-test"
