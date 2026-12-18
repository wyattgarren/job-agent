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
