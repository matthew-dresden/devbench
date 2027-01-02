"""One non-blocking ``flock`` poll loop, shared by every caller that waits for a lock file with a bound."""

from __future__ import annotations

import contextlib
import fcntl
import time
from collections.abc import Generator
from pathlib import Path


@contextlib.contextmanager
def acquire_flock(
    lock_path: Path, timeout_seconds: float, poll_seconds: float, description: str
) -> Generator[None, None, None]:
    """Hold an exclusive ``fcntl.flock`` on ``lock_path`` for the duration of the ``with`` block.

    The file is created when absent and its directory must exist. The lock is taken with non-blocking attempts
    polled every ``poll_seconds`` (never sleeping past the deadline), so ``timeout_seconds`` is a hard bound on the
    wait. The lock is released when the block ends, normally or by an exception.

    Args:
        lock_path: The lock file.
        timeout_seconds: The longest wait for the lock. ``0`` makes exactly one attempt.
        poll_seconds: The longest pause between attempts.
        description: The message of the ``TimeoutError``, written by the caller so it can name what was waited for.

    Raises:
        ValueError: ``timeout_seconds`` is negative.
        TimeoutError: The lock was not free within ``timeout_seconds``; its message is ``description``.
        OSError: An unexpected error from ``fcntl.flock``.
    """
    if timeout_seconds < 0:
        raise ValueError(f"timeout_seconds must not be negative, got {timeout_seconds}.")
    with lock_path.open("w") as lock_fd:
        deadline = time.monotonic() + timeout_seconds
        while True:
            try:
                fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(description) from None
                time.sleep(min(poll_seconds, remaining))
        try:
            yield None
        finally:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
