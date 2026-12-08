from __future__ import annotations

import json
import subprocess

import pytest

from job_agent.llm.base import LLMError
from job_agent.llm.claude_code_client import ClaudeCodeLLMClient


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def test_complete_parses_structured_output(monkeypatch):
    payload = {
        "is_error": False,
        "result": '{"score": 80, "reason": "good fit"}',
        "structured_output": {"score": 80, "reason": "good fit"},
        "total_cost_usd": 0.01,
        "usage": {"input_tokens": 10},
    }
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: _completed(stdout=json.dumps(payload))
    )

    client = ClaudeCodeLLMClient()
    response = client.complete("score this job", response_schema={"type": "object"})

    assert response.parsed == {"score": 80, "reason": "good fit"}
    assert response.text == payload["result"]
    assert response.cost_info["total_cost_usd"] == 0.01


def test_complete_parses_json_with_trailing_garbage(monkeypatch):
    payload = {"is_error": False, "result": "pong"}
    stdout = json.dumps(payload) + "\nClient.listTools() called but server does not advertise tools\n"
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _completed(stdout=stdout))

    client = ClaudeCodeLLMClient()
    response = client.complete("ping")

    assert response.text == "pong"


def test_complete_raises_on_is_error(monkeypatch):
    payload = {"is_error": True, "result": "model not found"}
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _completed(stdout=json.dumps(payload), returncode=1))

    client = ClaudeCodeLLMClient()
    with pytest.raises(LLMError, match="model not found"):
        client.complete("hi")


def test_complete_raises_on_timeout(monkeypatch):
    def raise_timeout(*a, **k):
        raise subprocess.TimeoutExpired(cmd="claude", timeout=1)

    monkeypatch.setattr(subprocess, "run", raise_timeout)

    client = ClaudeCodeLLMClient()
    with pytest.raises(LLMError, match="timed out"):
        client.complete("hi", timeout_s=1)


def test_complete_raises_on_missing_binary(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError()))

    client = ClaudeCodeLLMClient(binary="not-a-real-binary")
    with pytest.raises(LLMError, match="not found"):
        client.complete("hi")


def test_model_flag_passed_through(monkeypatch):
    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        return _completed(stdout=json.dumps({"is_error": False, "result": "ok"}))

    monkeypatch.setattr(subprocess, "run", fake_run)

    client = ClaudeCodeLLMClient(model="sonnet")
    client.complete("hi", system="be nice")

    assert "--model" in captured["argv"]
    assert "sonnet" in captured["argv"]
    assert "--system-prompt" in captured["argv"]


def test_complete_strips_dyld_vars_from_subprocess_env(monkeypatch):
    monkeypatch.setenv("DYLD_LIBRARY_PATH", "/usr/local/lib:/opt/homebrew/lib")
    monkeypatch.setenv("PATH", "/opt/homebrew/bin:/usr/bin:/bin")
    captured = {}

    def fake_run(argv, **kwargs):
        captured["env"] = kwargs.get("env")
        return _completed(stdout=json.dumps({"is_error": False, "result": "ok"}))

    monkeypatch.setattr(subprocess, "run", fake_run)

    client = ClaudeCodeLLMClient()
    client.complete("hi")

    assert captured["env"] is not None
    assert not any(k.startswith("DYLD_") for k in captured["env"])
    assert captured["env"]["PATH"] == "/opt/homebrew/bin:/usr/bin:/bin"
