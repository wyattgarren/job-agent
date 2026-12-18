"""`python -m job_agent update`: pull the latest main and restart the dashboard.

Replaces the copy-paste line
`git pull && launchctl kickstart -k gui/$(id -u)/com.wyattgarren.jobagent.dashboard`.
Only the dashboard is restarted: the scheduled run starts a fresh Python
process each time, so it picks up new code on its own.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from job_agent.config import PROJECT_ROOT
from job_agent.scheduling.launchd import DASHBOARD_LABEL, InstallError, kickstart

# Files whose change means the venv needs `pip install -e ".[dev]"` again.
_DEPENDENCY_FILES = {"pyproject.toml"}


class UpdateError(Exception):
    pass


@dataclass
class UpdateResult:
    old_head: str
    new_head: str
    commits: list[str] = field(default_factory=list)
    changed_files: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return self.old_head != self.new_head

    @property
    def dependencies_changed(self) -> bool:
        return any(Path(f).name in _DEPENDENCY_FILES for f in self.changed_files)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise UpdateError("git is not installed or not on PATH.") from exc


def _git_ok(repo: Path, *args: str) -> str:
    result = _git(repo, *args)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise UpdateError(f"`git {' '.join(args)}` failed ({result.returncode}): {detail}")
    return result.stdout.strip()


def pull(repo: Path = PROJECT_ROOT) -> UpdateResult:
    """Fast-forward the checkout. Never merges or opens an editor.

    --ff-only means local commits or a diverged branch stop the update with
    git's own explanation instead of creating a merge commit.
    """
    old_head = _git_ok(repo, "rev-parse", "HEAD")
    result = _git(repo, "pull", "--ff-only")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise UpdateError(f"git pull failed, nothing was changed or restarted.\n{detail}")
    new_head = _git_ok(repo, "rev-parse", "HEAD")
    update = UpdateResult(old_head=old_head, new_head=new_head)
    if update.changed:
        span = f"{old_head}..{new_head}"
        update.commits = _git_ok(repo, "log", "--oneline", "--no-decorate", span).splitlines()
        update.changed_files = _git_ok(repo, "diff", "--name-only", span).splitlines()
    return update


def restart_dashboard() -> None:
    try:
        kickstart(DASHBOARD_LABEL, restart=True)
    except InstallError as exc:
        raise UpdateError(f"Code updated, but the dashboard did not restart. {exc}") from exc


def format_pull(update: UpdateResult) -> str:
    if not update.changed:
        return f"Already up to date at {update.new_head[:7]}."
    lines = [
        f"Updated {update.old_head[:7]} -> {update.new_head[:7]} "
        f"({len(update.commits)} commit{'s' if len(update.commits) != 1 else ''}):"
    ]
    lines += [f"  {c}" for c in update.commits]
    if update.dependencies_changed:
        lines.append(
            'Dependencies changed: run `pip install -e ".[dev]"` with the .venv active, '
            "then `python -m job_agent update` again to restart the dashboard."
        )
    return "\n".join(lines)
