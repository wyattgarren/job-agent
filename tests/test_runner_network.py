from __future__ import annotations

import job_agent.runner.network as network_module
from job_agent.runner.network import wait_for_internet


def test_wait_for_internet_returns_true_immediately_when_online(monkeypatch):
    monkeypatch.setattr(network_module, "_is_online", lambda: True)
    sleeps = []
    monkeypatch.setattr(network_module.time, "sleep", lambda s: sleeps.append(s))

    assert wait_for_internet(max_wait_seconds=600, check_interval_seconds=30) is True
    assert sleeps == []


def test_wait_for_internet_returns_false_after_deadline_when_offline(monkeypatch):
    monkeypatch.setattr(network_module, "_is_online", lambda: False)
    monkeypatch.setattr(network_module.time, "sleep", lambda s: None)

    fake_now = [0.0]

    def fake_monotonic():
        fake_now[0] += 30
        return fake_now[0]

    monkeypatch.setattr(network_module.time, "monotonic", fake_monotonic)

    assert wait_for_internet(max_wait_seconds=90, check_interval_seconds=30) is False


def test_wait_for_internet_recovers_partway_through(monkeypatch):
    calls = {"n": 0}

    def flaky_online():
        calls["n"] += 1
        return calls["n"] >= 3

    monkeypatch.setattr(network_module, "_is_online", flaky_online)
    monkeypatch.setattr(network_module.time, "sleep", lambda s: None)

    assert wait_for_internet(max_wait_seconds=600, check_interval_seconds=30) is True
    assert calls["n"] == 3
