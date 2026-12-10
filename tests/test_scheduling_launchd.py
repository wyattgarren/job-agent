from __future__ import annotations

import plistlib

import job_agent.scheduling.launchd as launchd_module
from job_agent.config import PROJECT_ROOT, Settings
from job_agent.scheduling.launchd import (
    DASHBOARD_LABEL,
    SCHEDULED_LABEL,
    install,
    render_dashboard_plist,
    render_scheduled_plist,
    status,
    uninstall,
)


def test_render_scheduled_plist_has_expected_keys(monkeypatch):
    monkeypatch.setattr(launchd_module.shutil, "which", lambda name: "/opt/homebrew/bin/claude")
    settings = Settings()

    xml = render_scheduled_plist(settings)
    plist = plistlib.loads(xml.encode("utf-8"))

    assert plist["Label"] == SCHEDULED_LABEL
    assert plist["ProgramArguments"][:3] == ["/usr/bin/caffeinate", "-i", "-s"]
    assert plist["ProgramArguments"][3] == str(PROJECT_ROOT / ".venv" / "bin" / "python3")
    assert plist["ProgramArguments"][4:] == ["-m", "job_agent", "scheduled-run"]
    assert plist["WorkingDirectory"] == str(PROJECT_ROOT)
    assert plist["StartCalendarInterval"] == [
        {"Hour": 7, "Minute": 30},
        {"Hour": 18, "Minute": 0},
    ]
    assert plist["StandardOutPath"] == str(PROJECT_ROOT / "logs" / "scheduled.log")
    assert plist["StandardErrorPath"] == str(PROJECT_ROOT / "logs" / "scheduled.log")
    assert plist["EnvironmentVariables"]["PATH"].startswith("/opt/homebrew/bin")
    assert not any(k.startswith("DYLD_") for k in plist["EnvironmentVariables"])
    assert "DYLD" not in xml


def test_render_scheduled_plist_uses_configured_times(monkeypatch):
    monkeypatch.setattr(launchd_module.shutil, "which", lambda name: "/opt/homebrew/bin/claude")
    settings = Settings()
    settings.schedule.morning_time = "06:15"
    settings.schedule.evening_time = "19:45"

    plist = plistlib.loads(render_scheduled_plist(settings).encode("utf-8"))

    assert plist["StartCalendarInterval"] == [
        {"Hour": 6, "Minute": 15},
        {"Hour": 19, "Minute": 45},
    ]


def test_render_scheduled_plist_falls_back_when_claude_not_found(monkeypatch):
    monkeypatch.setattr(launchd_module.shutil, "which", lambda name: None)
    settings = Settings()

    plist = plistlib.loads(render_scheduled_plist(settings).encode("utf-8"))

    assert "/opt/homebrew/bin" in plist["EnvironmentVariables"]["PATH"]
    assert "/usr/bin" in plist["EnvironmentVariables"]["PATH"]


def test_render_dashboard_plist_has_expected_keys(monkeypatch):
    monkeypatch.setattr(launchd_module.shutil, "which", lambda name: "/opt/homebrew/bin/claude")
    settings = Settings()
    settings.schedule.dashboard_port = 9000

    xml = render_dashboard_plist(settings)
    plist = plistlib.loads(xml.encode("utf-8"))

    assert plist["Label"] == DASHBOARD_LABEL
    assert plist["ProgramArguments"][0] == str(PROJECT_ROOT / ".venv" / "bin" / "python3")
    assert plist["ProgramArguments"][1:] == [
        "-m", "job_agent", "dashboard", "--host", "127.0.0.1", "--port", "9000",
    ]
    assert plist["RunAtLoad"] is True
    assert plist["KeepAlive"] is True
    assert plist["ThrottleInterval"] == 30
    assert plist["StandardOutPath"] == str(PROJECT_ROOT / "logs" / "dashboard.log")
    assert not any(k.startswith("DYLD_") for k in plist["EnvironmentVariables"])
    assert "DYLD" not in xml


def test_install_writes_plist_and_calls_launchctl_bootstrap(tmp_path, monkeypatch):
    monkeypatch.setattr(launchd_module, "LAUNCH_AGENTS_DIR", tmp_path)
    monkeypatch.setattr(launchd_module.os, "getuid", lambda: 501)
    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(launchd_module.subprocess, "run", fake_run)

    install("com.example.test", "<xml>fake-plist</xml>")

    plist_path = tmp_path / "com.example.test.plist"
    assert plist_path.read_text() == "<xml>fake-plist</xml>"
    assert captured["argv"] == ["launchctl", "bootstrap", "gui/501", str(plist_path)]


def test_uninstall_calls_launchctl_bootout_and_removes_plist(tmp_path, monkeypatch):
    monkeypatch.setattr(launchd_module, "LAUNCH_AGENTS_DIR", tmp_path)
    monkeypatch.setattr(launchd_module.os, "getuid", lambda: 501)
    plist_path = tmp_path / "com.example.test.plist"
    plist_path.write_text("<xml>fake-plist</xml>")
    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(launchd_module.subprocess, "run", fake_run)

    uninstall("com.example.test")

    assert captured["argv"] == ["launchctl", "bootout", "gui/501/com.example.test"]
    assert not plist_path.exists()


def test_status_reports_not_loaded_on_nonzero_exit(monkeypatch):
    monkeypatch.setattr(launchd_module.os, "getuid", lambda: 501)
    monkeypatch.setattr(
        launchd_module.subprocess, "run",
        lambda argv, **k: type("R", (), {"returncode": 1, "stdout": ""})(),
    )

    assert status("com.example.test") == "com.example.test: not loaded"


def test_status_returns_launchctl_output_on_success(monkeypatch):
    monkeypatch.setattr(launchd_module.os, "getuid", lambda: 501)
    monkeypatch.setattr(
        launchd_module.subprocess, "run",
        lambda argv, **k: type("R", (), {"returncode": 0, "stdout": "state = running\n"})(),
    )

    assert status("com.example.test") == "state = running\n"
