from __future__ import annotations

from job_agent.runner.lock import release_run_lock, run_lock, try_acquire_run_lock


def test_run_lock_acquires_when_free(tmp_path):
    path = tmp_path / "run.lock"
    with run_lock(path) as acquired:
        assert acquired is True


def test_run_lock_fails_while_already_held(tmp_path):
    path = tmp_path / "run.lock"
    held_fd = try_acquire_run_lock(path)
    assert held_fd is not None

    with run_lock(path) as acquired:
        assert acquired is False

    release_run_lock(held_fd)


def test_run_lock_can_be_reacquired_after_release(tmp_path):
    path = tmp_path / "run.lock"
    with run_lock(path) as first:
        assert first is True

    with run_lock(path) as second:
        assert second is True


def test_try_acquire_and_release_round_trip(tmp_path):
    path = tmp_path / "run.lock"
    fd = try_acquire_run_lock(path)
    assert fd is not None
    assert try_acquire_run_lock(path) is None  # still held
    release_run_lock(fd)
    fd2 = try_acquire_run_lock(path)
    assert fd2 is not None
    release_run_lock(fd2)


def test_holder_pid_written_on_acquire_and_cleared_on_release(tmp_path):
    import os

    from job_agent.runner.lock import read_lock_holder, run_lock

    path = tmp_path / "run.lock"
    assert read_lock_holder(path) is None
    with run_lock(path) as acquired:
        assert acquired
        assert read_lock_holder(path) == os.getpid()
        # A second, refused attempt must not wipe the holder's PID.
        with run_lock(path) as second:
            assert not second
        assert read_lock_holder(path) == os.getpid()
    assert read_lock_holder(path) is None


def _start_process(*argv):
    import subprocess

    return subprocess.Popen(list(argv), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_reused_pid_of_another_program_is_not_a_run(tmp_path):
    # A force-killed run leaves its PID behind; macOS can later hand that
    # PID to an unrelated program. That must not look like a run.
    from job_agent.runner.lock import read_lock_holder

    other = _start_process("sleep", "30")
    try:
        path = tmp_path / "run.lock"
        path.write_text(str(other.pid))
        assert read_lock_holder(path) is None
    finally:
        other.kill()
        other.wait()


def test_live_job_agent_process_is_a_run(tmp_path):
    import sys
    import time

    from job_agent.runner.lock import read_lock_holder

    # Same shape as the real holders: `python -m job_agent ...`. A
    # stand-in script keeps the test from starting a real run.
    script = tmp_path / "job_agent_standin.py"
    script.write_text("import time\ntime.sleep(30)\n")
    holder = _start_process(sys.executable, str(script), "-m", "job_agent", "scheduled-run")
    try:
        path = tmp_path / "run.lock"
        path.write_text(str(holder.pid))
        deadline = time.monotonic() + 5
        while read_lock_holder(path) is None and time.monotonic() < deadline:
            time.sleep(0.05)  # ps can briefly show the pre-exec command
        assert read_lock_holder(path) == holder.pid
    finally:
        holder.kill()
        holder.wait()


def test_unreadable_command_line_still_counts_as_a_run(tmp_path, monkeypatch):
    # If ps can't be run, keep refusing: a stuck "busy" beats two runs.

    from job_agent.runner import lock as lock_module

    other = _start_process("sleep", "30")
    try:
        def no_ps(*args, **kwargs):
            raise FileNotFoundError("ps")

        monkeypatch.setattr(lock_module.subprocess, "run", no_ps)
        path = tmp_path / "run.lock"
        path.write_text(str(other.pid))
        assert lock_module.read_lock_holder(path) == other.pid
    finally:
        other.kill()
        other.wait()


def test_own_pid_left_by_a_killed_run_is_not_a_run(tmp_path):
    # The restarted dashboard can be handed the PID a killed run left in
    # the file. It doesn't hold the lock, so that's not a run.
    import os

    from job_agent.runner.lock import read_lock_holder

    path = tmp_path / "run.lock"
    path.write_text(str(os.getpid()))
    assert read_lock_holder(path) is None


def test_dashboard_process_is_not_a_run(tmp_path):
    import sys
    import time

    from job_agent.runner.lock import read_lock_holder

    script = tmp_path / "job_agent_standin.py"
    script.write_text("import time\ntime.sleep(30)\n")
    dashboard = _start_process(
        sys.executable, str(script), "-m", "job_agent", "dashboard", "--port", "8000"
    )
    try:
        import subprocess

        # Wait until ps shows the dashboard command, so the check below
        # can't pass just because the child hadn't exec'd yet.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            shown = subprocess.run(
                ["ps", "-p", str(dashboard.pid), "-o", "command="],
                capture_output=True, text=True,
            ).stdout
            if "dashboard" in shown:
                break
            time.sleep(0.05)
        assert "dashboard" in shown
        path = tmp_path / "run.lock"
        path.write_text(str(dashboard.pid))
        assert read_lock_holder(path) is None
    finally:
        dashboard.kill()
        dashboard.wait()
