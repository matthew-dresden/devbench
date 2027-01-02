"""The runner: run the declared commands of one tier, in order, and say how the run ended.

Each command is split by shell quoting rules and run without a shell, in the repository checkout, as the leader of a
process group of its own, with its standard input at the null device and its output on disk. The first command that
exits non-zero ends the tier. The tier has one time bound; a run that outlives it, or that is interrupted, has its
whole process group stopped (SIGTERM, then SIGKILL after a grace period) and is recorded as aborted, so it can never
be taken for a pass.
"""

from __future__ import annotations

import contextlib
import os
import shlex
import signal
import subprocess
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from devbench.constants import (
    SUBPROCESS_ERROR_EXIT_CODE,
    VERIFICATION_ABORT_INTERRUPTED,
    VERIFICATION_ABORT_TIMEOUT,
    VERIFICATION_POLL_SECONDS,
    VERIFICATION_RESULT_ABORTED,
    VERIFICATION_RESULT_FAIL,
    VERIFICATION_RESULT_PASS,
)

_TERMINATION_SIGNALS = (signal.SIGINT, signal.SIGTERM)


@dataclass(frozen=True)
class RunOutcome:
    """How a run ended; ``exit_code`` is that of the command that ended it, ``None`` when it was aborted."""

    result: str
    abort_reason: str | None
    exit_code: int | None
    failed_command_index: int | None


@contextlib.contextmanager
def raise_on_termination() -> Iterator[None]:
    """Turn SIGINT and SIGTERM into ``KeyboardInterrupt`` inside the block, so a run can stop its commands first.

    Only the main thread can install a signal handler, so only the main thread can use this.
    """

    def interrupt(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    previous = {sent: signal.signal(sent, interrupt) for sent in _TERMINATION_SIGNALS}
    try:
        yield
    finally:
        for sent, handler in previous.items():
            signal.signal(sent, handler)


def group_is_alive(group: int) -> bool:
    """Whether any process is left in process group ``group``. Signal 0 only looks; it sends nothing.

    A group that belongs to another user exists, so it counts as alive.
    """
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _kill_group(process: subprocess.Popen[bytes], grace_seconds: float) -> None:
    """Stop the process group that ``process`` leads: SIGTERM, then SIGKILL after ``grace_seconds``, then reap it."""
    group = process.pid
    with contextlib.suppress(ProcessLookupError):
        os.killpg(group, signal.SIGTERM)
    deadline = time.monotonic() + grace_seconds
    while group_is_alive(group) and time.monotonic() < deadline:
        time.sleep(VERIFICATION_POLL_SECONDS)
        process.poll()
    with contextlib.suppress(ProcessLookupError):
        os.killpg(group, signal.SIGKILL)
    process.wait()


def _wait_until(process: subprocess.Popen[bytes], deadline: float) -> int | None:
    """The exit code of ``process``, or ``None`` when it is still running at ``deadline``."""
    try:
        return process.wait(timeout=max(deadline - time.monotonic(), 0))
    except subprocess.TimeoutExpired:
        return None


def _run_one(
    command: str,
    index: int,
    *,
    cwd: Path,
    log: BinaryIO,
    deadline: float,
    kill_grace_seconds: float,
    on_process_group: Callable[[int], None],
) -> RunOutcome | None:
    """Run one command; return how the tier ended if this command ended it, else ``None``."""
    argv = shlex.split(command)
    try:
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as exc:
        log.write(f"{argv[0]}: {exc}\n".encode())
        return RunOutcome(VERIFICATION_RESULT_FAIL, None, SUBPROCESS_ERROR_EXIT_CODE, index)
    try:
        on_process_group(process.pid)
        exit_code = _wait_until(process, deadline)
    except KeyboardInterrupt:
        _kill_group(process, kill_grace_seconds)
        return RunOutcome(VERIFICATION_RESULT_ABORTED, VERIFICATION_ABORT_INTERRUPTED, None, None)
    except Exception:
        _kill_group(process, kill_grace_seconds)
        raise
    if exit_code is None:
        _kill_group(process, kill_grace_seconds)
        return RunOutcome(VERIFICATION_RESULT_ABORTED, VERIFICATION_ABORT_TIMEOUT, None, None)
    if exit_code != 0:
        return RunOutcome(VERIFICATION_RESULT_FAIL, None, exit_code, index)
    return None


def run_commands(
    commands: Sequence[str],
    *,
    cwd: Path,
    log_path: Path,
    timeout_seconds: float,
    kill_grace_seconds: float,
    on_process_group: Callable[[int], None],
) -> RunOutcome:
    """Run ``commands`` in order in ``cwd`` and return how the tier ended.

    Args:
        commands: Command lines, each split by shell quoting rules and run without a shell.
        cwd: The repository checkout.
        log_path: Where the standard output and standard error of every command are written, as they arrive.
        timeout_seconds: The bound on the whole tier, not on each command.
        kill_grace_seconds: How long a process group gets to stop after SIGTERM before SIGKILL.
        on_process_group: Called with the process group id of each command, right after it starts.

    Returns:
        ``pass`` when every command exited 0; ``fail`` with the exit code and the index of the first command that did
        not (a missing executable is a ``fail`` with exit code 127 and the error in the log); ``aborted`` with reason
        ``timeout`` or ``interrupted`` (a ``KeyboardInterrupt``, which :func:`raise_on_termination` makes of SIGINT
        and SIGTERM).

    Raises:
        Exception: Any other exception raised while a command runs, after its process group was stopped.
    """
    deadline = time.monotonic() + timeout_seconds
    with log_path.open("ab") as log:
        for index, command in enumerate(commands):
            outcome = _run_one(
                command,
                index,
                cwd=cwd,
                log=log,
                deadline=deadline,
                kill_grace_seconds=kill_grace_seconds,
                on_process_group=on_process_group,
            )
            if outcome is not None:
                return outcome
    return RunOutcome(VERIFICATION_RESULT_PASS, None, 0, None)
