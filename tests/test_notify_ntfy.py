from __future__ import annotations

import httpx
import pytest

from job_agent.config import Settings
from job_agent.notify import ntfy


def test_send_notification_skips_when_no_topic(monkeypatch):
    called = {}
    monkeypatch.setattr(httpx, "post", lambda *a, **k: called.setdefault("called", True))
    settings = Settings(ntfy_topic=None)

    result = ntfy.send_notification(settings, "hello")

    assert result is False
    assert "called" not in called


def test_send_notification_posts_to_configured_topic(monkeypatch):
    captured = {}

    def fake_post(url, content=None, timeout=None):
        captured["url"] = url
        captured["content"] = content
        return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    settings = Settings(ntfy_topic="my-topic")

    result = ntfy.send_notification(settings, "3 ready for approval, 0 need you, 0 failed.")

    assert result is True
    assert captured["url"] == "https://ntfy.sh/my-topic"
    assert captured["content"] == b"3 ready for approval, 0 need you, 0 failed."


def test_send_notification_returns_false_on_http_error(monkeypatch):
    def fake_post(url, content=None, timeout=None):
        raise httpx.ConnectError("connection refused", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    settings = Settings(ntfy_topic="my-topic")

    result = ntfy.send_notification(settings, "hello")

    assert result is False
