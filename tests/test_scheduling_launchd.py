from __future__ import annotations

import plistlib

import pytest

import job_agent.scheduling.launchd as launchd_module
from job_agent.config import PROJECT_ROOT, Settings
from job_agent.scheduling.launchd import (
    DASHBOARD_LABEL,
    SCHEDULED_LABEL,
    InstallError,
    install,
    installed_paths_problem,
    kickstart,
    render_dashboard_plist,
    render_scheduled_plist,
    status,
    status_summary,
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


def _fake_plist(tmp_path) -> str:
    """A plist whose interpreter and working dir exist, logging under tmp_path/logs."""
    python = tmp_path / ".venv" / "bin" / "python3"
    python.parent.mkdir(parents=True)
    python.write_text("")
    return plistlib.dumps(
        {
            "Label": "com.example.test",
            "ProgramArguments": [str(python), "-m", "job_agent", "scheduled-run"],
            "WorkingDirectory": str(tmp_path),
            "StandardOutPath": str(tmp_path / "logs" / "scheduled.log"),
            "StandardErrorPath": str(tmp_path / "logs" / "scheduled.log"),
        }
    ).decode("utf-8")


def _record_runs(monkeypatch, returncode=0, stderr="", print_returncode=1):
    """Fake launchctl. `print` (the is-loaded check) returns print_returncode;
    every other verb returns returncode."""
    calls = []
    monkeypatch.setattr(launchd_module.time, "sleep", lambda s: None)

    def fake_run(argv, **kwargs):
        calls.append(argv)
        rc = print_returncode if argv[1] == "print" else returncode
        return type("R", (), {"returncode": rc, "stdout": "", "stderr": stderr})()

    monkeypatch.setattr(launchd_module.subprocess, "run", fake_run)
    return calls


def test_install_boots_out_then_bootstraps(tmp_path, monkeypatch):
    agents = tmp_path / "LaunchAgents"
    monkeypatch.setattr(launchd_module, "LAUNCH_AGENTS_DIR", agents)
    monkeypatch.setattr(launchd_module.os, "getuid", lambda: 501)
    calls = _record_runs(monkeypatch)
    xml = _fake_plist(tmp_path)

    install("com.example.test", xml)

    plist_path = agents / "com.example.test.plist"
    assert plist_path.read_text() == xml
    # bootout first so reinstalling (e.g. after moving the repo) doesn't
    # hit "Bootstrap failed: 5: Input/output error".
    assert calls == [
        ["launchctl", "bootout", "gui/501/com.example.test"],
        ["launchctl", "print", "gui/501/com.example.test"],
        ["launchctl", "enable", "gui/501/com.example.test"],
        ["launchctl", "bootstrap", "gui/501", str(plist_path)],
    ]
    # launchd won't create the log folder itself.
    assert (tmp_path / "logs").is_dir()


def test_install_raises_readable_error_when_bootstrap_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(launchd_module, "LAUNCH_AGENTS_DIR", tmp_path / "LaunchAgents")
    monkeypatch.setattr(launchd_module.os, "getuid", lambda: 501)
    _record_runs(monkeypatch, returncode=5, stderr="Bootstrap failed: 5: Input/output error")

    with pytest.raises(InstallError, match="Input/output error"):
        install("com.example.test", _fake_plist(tmp_path))


def test_install_waits_for_bootout_to_finish_before_bootstrap(tmp_path, monkeypatch):
    monkeypatch.setattr(launchd_module, "LAUNCH_AGENTS_DIR", tmp_path / "LaunchAgents")
    monkeypatch.setattr(launchd_module.os, "getuid", lambda: 501)
    monkeypatch.setattr(launchd_module.time, "sleep", lambda s: None)
    calls = []
    still_loaded = iter([0, 0, 1])  # loaded twice after bootout, then gone

    def fake_run(argv, **kwargs):
        calls.append(argv[1])
        rc = next(still_loaded) if argv[1] == "print" else 0
        return type("R", (), {"returncode": rc, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(launchd_module.subprocess, "run", fake_run)

    install("com.example.test", _fake_plist(tmp_path))

    assert calls == ["bootout", "print", "print", "print", "enable", "bootstrap"]


def test_install_retries_bootstrap_on_error_5(tmp_path, monkeypatch):
    monkeypatch.setattr(launchd_module, "LAUNCH_AGENTS_DIR", tmp_path / "LaunchAgents")
    monkeypatch.setattr(launchd_module.os, "getuid", lambda: 501)
    monkeypatch.setattr(launchd_module.time, "sleep", lambda s: None)
    bootstrap_results = iter([5, 0])
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv[1])
        if argv[1] == "bootstrap":
            rc = next(bootstrap_results)
        else:
            rc = 1 if argv[1] == "print" else 0
        return type("R", (), {"returncode": rc, "stdout": "", "stderr": "5: Input/output error"})()

    monkeypatch.setattr(launchd_module.subprocess, "run", fake_run)

    install("com.example.test", _fake_plist(tmp_path))

    assert calls.count("bootstrap") == 2


def test_install_does_not_retry_other_bootstrap_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(launchd_module, "LAUNCH_AGENTS_DIR", tmp_path / "LaunchAgents")
    monkeypatch.setattr(launchd_module.os, "getuid", lambda: 501)
    calls = _record_runs(monkeypatch, returncode=37, stderr="nope")

    with pytest.raises(InstallError, match="37"):
        install("com.example.test", _fake_plist(tmp_path))
    assert [c[1] for c in calls].count("bootstrap") == 1


def test_install_refuses_when_venv_python_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(launchd_module, "LAUNCH_AGENTS_DIR", tmp_path / "LaunchAgents")
    calls = _record_runs(monkeypatch)
    xml = plistlib.dumps(
        {"Label": "x", "ProgramArguments": [str(tmp_path / "nope" / "python3")]}
    ).decode("utf-8")

    with pytest.raises(InstallError, match="does not exist"):
        install("com.example.test", xml)
    assert calls == []


def test_installed_paths_problem_flags_moved_checkout(tmp_path, monkeypatch):
    monkeypatch.setattr(launchd_module, "LAUNCH_AGENTS_DIR", tmp_path)
    old = plistlib.dumps(
        {"ProgramArguments": ["/old/job-agent/.venv/bin/python3"], "WorkingDirectory": "/old/job-agent"}
    )
    (tmp_path / "com.example.test.plist").write_bytes(old)
    current = plistlib.dumps(
        {"ProgramArguments": ["/new/job-agent/.venv/bin/python3"], "WorkingDirectory": "/new/job-agent"}
    ).decode("utf-8")

    problem = installed_paths_problem("com.example.test", current)

    assert problem is not None and "/old/job-agent" in problem
    assert installed_paths_problem("com.example.test", old.decode("utf-8")) is None


def test_installed_paths_problem_when_never_installed(tmp_path, monkeypatch):
    monkeypatch.setattr(launchd_module, "LAUNCH_AGENTS_DIR", tmp_path)
    assert "schedule install" in installed_paths_problem("com.example.test", "")


def test_kickstart_calls_launchctl_and_explains_when_not_loaded(monkeypatch):
    monkeypatch.setattr(launchd_module.os, "getuid", lambda: 501)
    calls = _record_runs(monkeypatch)
    kickstart("com.example.test")
    assert calls == [["launchctl", "kickstart", "gui/501/com.example.test"]]

    _record_runs(monkeypatch, returncode=113, stderr="Could not find service")
    with pytest.raises(InstallError, match="schedule install"):
        kickstart("com.example.test")


def test_status_summary_shows_last_exit_code(tmp_path, monkeypatch):
    monkeypatch.setattr(launchd_module, "LAUNCH_AGENTS_DIR", tmp_path)
    monkeypatch.setattr(launchd_module.os, "getuid", lambda: 501)
    xml = plistlib.dumps({"ProgramArguments": ["p"], "WorkingDirectory": "/w"}).decode("utf-8")
    (tmp_path / "com.example.test.plist").write_text(xml)
    monkeypatch.setattr(
        launchd_module.subprocess, "run",
        lambda argv, **k: type(
            "R", (), {"returncode": 0, "stdout": "\tstate = not running\n\truns = 2\n\tlast exit code = 1\n"}
        )(),
    )

    out = status_summary("com.example.test", xml)

    assert "loaded: yes" in out
    assert "last exit code = 1" in out
    assert "runs = 2" in out
    assert "paths: match this checkout" in out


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
