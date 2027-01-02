"""Tests for devbench.utils.locking: one non-blocking flock poll loop with a bounded wait."""

from __future__ import annotations

import errno
import fcntl
import threading
import time
import types
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from devbench.constants import SESSION_BACKLOG_LOCK_NAME
from devbench.session import flock_backlog
from devbench.utils import locking
from devbench.utils.locking import acquire_flock

DESCRIPTION = "could not take the lock of the test"
POLL_SECONDS = 0.01
WAIT_SECONDS = 0.2


@contextmanager
def held_elsewhere(lock_path: Path) -> Iterator[None]:
    """Hold the flock on ``lock_path`` through a descriptor of its own, as another process would."""
    with lock_path.open("w") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def test_acquires_and_holds_the_lock_until_the_block_ends(tmp_path: Path) -> None:
    lock_path = tmp_path / "lock"

    with acquire_flock(lock_path, WAIT_SECONDS, POLL_SECONDS, DESCRIPTION) as held:
        assert held is None
        assert lock_path.exists()
        with pytest.raises(TimeoutError), acquire_flock(lock_path, 0, POLL_SECONDS, DESCRIPTION):
            pass

    with acquire_flock(lock_path, 0, POLL_SECONDS, DESCRIPTION):
        pass


def test_times_out_with_the_description_of_the_caller(tmp_path: Path) -> None:
    lock_path = tmp_path / "lock"

    with held_elsewhere(lock_path), pytest.raises(TimeoutError) as raised:
        with acquire_flock(lock_path, WAIT_SECONDS, POLL_SECONDS, DESCRIPTION):
            pass

    assert str(raised.value) == DESCRIPTION


def test_a_timeout_of_zero_is_one_try_and_never_sleeps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock_path = tmp_path / "lock"

    def refuse_to_sleep(seconds: float) -> None:
        raise AssertionError(f"slept {seconds}s")

    monkeypatch.setattr(locking, "time", types.SimpleNamespace(monotonic=time.monotonic, sleep=refuse_to_sleep))

    with acquire_flock(lock_path, 0, POLL_SECONDS, DESCRIPTION):
        pass
    with held_elsewhere(lock_path), pytest.raises(TimeoutError):
        with acquire_flock(lock_path, 0, POLL_SECONDS, DESCRIPTION):
            pass


def test_a_negative_timeout_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="timeout_seconds"):
        with acquire_flock(tmp_path / "lock", -1, POLL_SECONDS, DESCRIPTION):
            pass


def test_releases_the_lock_when_the_block_raises(tmp_path: Path) -> None:
    lock_path = tmp_path / "lock"

    with pytest.raises(RuntimeError, match="boom"):
        with acquire_flock(lock_path, WAIT_SECONDS, POLL_SECONDS, DESCRIPTION):
            raise RuntimeError("boom")

    with acquire_flock(lock_path, 0, POLL_SECONDS, DESCRIPTION):
        pass


def test_two_holders_exclude_each_other_and_the_waiter_gets_the_lock_on_release(tmp_path: Path) -> None:
    lock_path = tmp_path / "lock"
    holding = threading.Event()
    release = threading.Event()
    acquired_by_waiter = threading.Event()

    def holder() -> None:
        with acquire_flock(lock_path, WAIT_SECONDS, POLL_SECONDS, DESCRIPTION):
            holding.set()
            release.wait(timeout=30)

    def waiter() -> None:
        with acquire_flock(lock_path, 30, POLL_SECONDS, DESCRIPTION):
            acquired_by_waiter.set()

    holder_thread = threading.Thread(target=holder)
    holder_thread.start()
    assert holding.wait(timeout=30)
    waiter_thread = threading.Thread(target=waiter)
    waiter_thread.start()
    assert not acquired_by_waiter.wait(timeout=0.3)

    release.set()
    holder_thread.join(timeout=30)
    waiter_thread.join(timeout=30)

    assert acquired_by_waiter.is_set()


def test_an_unexpected_os_error_propagates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_flock(descriptor: int, operation: int) -> None:
        raise OSError(errno.EBADF, "Bad file descriptor")

    broken = types.SimpleNamespace(
        flock=broken_flock, LOCK_EX=fcntl.LOCK_EX, LOCK_NB=fcntl.LOCK_NB, LOCK_UN=fcntl.LOCK_UN
    )
    monkeypatch.setattr(locking, "fcntl", broken)

    with pytest.raises(OSError, match="Bad file descriptor"):
        with acquire_flock(tmp_path / "lock", WAIT_SECONDS, POLL_SECONDS, DESCRIPTION):
            pass


def test_the_wait_ends_at_its_deadline_and_not_a_whole_poll_later(tmp_path: Path) -> None:
    lock_path = tmp_path / "lock"
    started = time.monotonic()

    with held_elsewhere(lock_path), pytest.raises(TimeoutError):
        with acquire_flock(lock_path, 0.05, 1.0, DESCRIPTION):
            pass

    assert time.monotonic() - started < 0.5


def test_the_backlog_lock_timeout_message_is_unchanged_word_for_word(tmp_path: Path) -> None:
    lock_path = tmp_path / ".devbench" / SESSION_BACKLOG_LOCK_NAME
    lock_path.parent.mkdir()

    with held_elsewhere(lock_path), pytest.raises(TimeoutError) as raised:
        with flock_backlog(tmp_path, timeout_seconds=1):
            pass

    assert str(raised.value) == (
        "Could not acquire BACKLOG.lock within 1s. "
        f"Another devbench session is holding the lock at {lock_path}. "
        "Retry or investigate the holding process."
    )
