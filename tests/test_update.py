from __future__ import annotations

import argparse
import subprocess

import pytest

import job_agent.cli as cli_module
import job_agent.scheduling.launchd as launchd_module
import job_agent.update as update_module
from job_agent.scheduling.launchd import DASHBOARD_LABEL, InstallError, kickstart
from job_agent.update import UpdateError, UpdateResult, format_pull, pull


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _commit(repo, name, content, message):
    (repo / name).write_text(content)
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", message)


@pytest.fixture
def repos(tmp_path):
    """An 'origin' repo and a clone of it, like Wyatt's checkout of GitHub."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _git(origin, "config", "user.email", "t@example.com")
    _git(origin, "config", "user.name", "T")
    _commit(origin, "a.txt", "1", "first")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    _git(clone, "config", "user.email", "t@example.com")
    _git(clone, "config", "user.name", "T")
    return origin, clone


def test_pull_already_up_to_date(repos):
    _, clone = repos
    result = pull(clone)
    assert not result.changed
    assert result.commits == []
    assert format_pull(result).startswith("Already up to date at ")


def test_pull_fast_forwards_and_lists_commits(repos):
    origin, clone = repos
    _commit(origin, "b.txt", "2", "add b")
    _commit(origin, "pyproject.toml", "x", "bump deps")

    result = pull(clone)

    assert result.changed
    assert len(result.commits) == 2
    assert "add b" in result.commits[1] and "bump deps" in result.commits[0]
    assert set(result.changed_files) == {"b.txt", "pyproject.toml"}
    assert result.dependencies_changed
    text = format_pull(result)
    assert "(2 commits)" in text
    assert "pip install" in text


def test_pull_refuses_to_merge_diverged_branch(repos):
    origin, clone = repos
    _commit(origin, "b.txt", "2", "upstream")
    _commit(clone, "c.txt", "3", "local only")
    head_before = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=clone, capture_output=True, text=True
    ).stdout.strip()

    with pytest.raises(UpdateError, match="nothing was changed or restarted"):
        pull(clone)

    head_after = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=clone, capture_output=True, text=True
    ).stdout.strip()
    assert head_after == head_before


def test_pull_outside_a_repo_fails_cleanly(tmp_path):
    with pytest.raises(UpdateError, match="rev-parse"):
        pull(tmp_path)


def test_kickstart_restart_passes_k_and_names_dashboard_install(monkeypatch):
    monkeypatch.setattr(launchd_module.os, "getuid", lambda: 501)
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return type("R", (), {"returncode": 113, "stdout": "", "stderr": "Could not find service"})()

    monkeypatch.setattr(launchd_module.subprocess, "run", fake_run)
    with pytest.raises(InstallError, match="schedule install-dashboard"):
        kickstart(DASHBOARD_LABEL, restart=True)
    assert calls == [["launchctl", "kickstart", "-k", f"gui/501/{DASHBOARD_LABEL}"]]


def _fake_result(**kw):
    return UpdateResult(old_head="a" * 40, new_head=kw.pop("new_head", "b" * 40), **kw)


def test_cmd_update_pulls_then_restarts(monkeypatch, capsys):
    order = []
    monkeypatch.setattr(cli_module, "pull", lambda: order.append("pull") or _fake_result(commits=["bbbbbbb x"]))
    monkeypatch.setattr(cli_module, "restart_dashboard", lambda: order.append("restart"))

    cli_module.cmd_update(argparse.Namespace())

    assert order == ["pull", "restart"]
    out = capsys.readouterr().out
    assert "Updated aaaaaaa -> bbbbbbb (1 commit):" in out
    assert "Dashboard restarted" in out


def test_cmd_update_stops_before_restart_when_pull_fails(monkeypatch, capsys):
    def boom():
        raise UpdateError("git pull failed, nothing was changed or restarted.\nfatal: x")

    restarted = []
    monkeypatch.setattr(cli_module, "pull", boom)
    monkeypatch.setattr(cli_module, "restart_dashboard", lambda: restarted.append(True))

    with pytest.raises(SystemExit) as exc:
        cli_module.cmd_update(argparse.Namespace())

    assert exc.value.code == 1
    assert restarted == []
    assert "git pull failed" in capsys.readouterr().out


def test_cmd_update_skips_restart_when_dependencies_changed(monkeypatch, capsys):
    restarted = []
    monkeypatch.setattr(
        cli_module, "pull", lambda: _fake_result(commits=["b x"], changed_files=["pyproject.toml"])
    )
    monkeypatch.setattr(cli_module, "restart_dashboard", lambda: restarted.append(True))

    with pytest.raises(SystemExit):
        cli_module.cmd_update(argparse.Namespace())

    assert restarted == []
    assert "Dashboard not restarted" in capsys.readouterr().out


def test_cmd_update_reports_restart_failure(monkeypatch, capsys):
    def fail():
        raise UpdateError("Code updated, but the dashboard did not restart. not loaded")

    monkeypatch.setattr(cli_module, "pull", lambda: _fake_result(new_head="a" * 40))
    monkeypatch.setattr(cli_module, "restart_dashboard", fail)

    with pytest.raises(SystemExit):
        cli_module.cmd_update(argparse.Namespace())

    out = capsys.readouterr().out
    assert "Already up to date" in out
    assert "did not restart" in out


def test_restart_dashboard_wraps_install_error(monkeypatch):
    def fail(label, restart=False):
        assert label == DASHBOARD_LABEL and restart
        raise InstallError("not loaded")

    monkeypatch.setattr(update_module, "kickstart", fail)
    with pytest.raises(UpdateError, match="Code updated, but the dashboard did not restart"):
        update_module.restart_dashboard()


def test_update_is_a_cli_command():
    args = cli_module.build_parser().parse_args(["update"])
    assert args.func is cli_module.cmd_update
