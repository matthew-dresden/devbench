"""The selector of the fast tier: run the declared command that turns changed paths into selectors, and use its lines.

A selector is a command line declared with ``tiers.fast.select``. It reads the changed paths on standard input, one per
line, and prints one selector per line (a test file, a test id, whatever the fast commands take). The lines replace the
placeholder ``{selected}`` in the fast commands, each as an argument of its own, so no line is ever read as shell text,
as an option devbench knows, or as anything but one argument.

The selector runs without a shell, in the checkout, with the environment of the caller and in a process group of its
own. Its standard error is discarded. A selector that cannot start, exits non-zero, prints nothing, prints more than
the cap or something that is not UTF-8 text, or outlives its time bound, is a :class:`SelectionFallbackError` that names
one fixed reason and nothing the selector printed; the request then runs the full tier. A timeout, too much output or
an interrupt stops the whole group at once (SIGKILL, because a selector only reads).
"""

from __future__ import annotations

import contextlib
import os
import select
import selectors
import shlex
import signal
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path
from typing import IO, cast

from devbench.constants import (
    VERIFICATION_FALLBACK_CHANGED_PATHS_UNAVAILABLE,
    VERIFICATION_FALLBACK_SELECTOR_EMPTY,
    VERIFICATION_FALLBACK_SELECTOR_FAILED,
    VERIFICATION_FALLBACK_SELECTOR_OUTPUT_INVALID,
    VERIFICATION_FALLBACK_SELECTOR_START_FAILED,
    VERIFICATION_FALLBACK_SELECTOR_TIMEOUT,
    VERIFICATION_SELECT_OUTPUT_MAX_BYTES,
    VERIFICATION_SELECTED_PLACEHOLDER,
)

_READ_CHUNK_BYTES = 65536


class SelectionFallbackError(Exception):
    """No selection could be made. ``reason`` is one of the fixed ``VERIFICATION_FALLBACK_*`` reasons.

    The message is the reason and nothing else: what the selector printed, and any error, stay out of it.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def takes_selection(command: str) -> bool:
    """Whether ``command`` holds the placeholder as one whole argument, however it is quoted."""
    return VERIFICATION_SELECTED_PLACEHOLDER in shlex.split(command)


def substitute(command: str, selected: Sequence[str]) -> str:
    """``command`` with its placeholder argument replaced by the ``selected`` lines, each as an argument of its own.

    The command is split by shell quoting rules, the one argument that is the placeholder becomes the lines, and the
    arguments are joined back with quoting, so splitting the result gives exactly those arguments. A command without
    the placeholder is returned as it was declared.
    """
    arguments = shlex.split(command)
    if VERIFICATION_SELECTED_PLACEHOLDER not in arguments:
        return command
    return shlex.join(
        line
        for argument in arguments
        for line in (selected if argument == VERIFICATION_SELECTED_PLACEHOLDER else (argument,))
    )


def _stop_group(process: subprocess.Popen[bytes]) -> None:
    """SIGKILL the process group that ``process`` leads, then reap it.

    The group id is the pid of ``process``, which is not reused while ``process`` is not reaped, so no other
    process can be signalled.
    """
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def _exchange(process: subprocess.Popen[bytes], payload: bytes, deadline: float) -> bytes:
    """Write ``payload`` to the standard input of ``process`` and read its standard output to the end.

    Both pipes are served by one thread without blocking, so a selector that reads nothing, or prints before it has
    read everything, cannot hold the run. Every wait ends at ``deadline``.

    Raises:
        SelectionFallbackError: The deadline passed, or the output is longer than the cap.
    """
    stdin = cast("IO[bytes]", process.stdin)
    stdout = cast("IO[bytes]", process.stdout)
    os.set_blocking(stdin.fileno(), False)
    os.set_blocking(stdout.fileno(), False)
    chunks: list[bytes] = []
    received = 0
    written = 0
    with selectors.DefaultSelector() as watcher:
        watcher.register(stdout, selectors.EVENT_READ)
        if payload:
            watcher.register(stdin, selectors.EVENT_WRITE)
        else:
            stdin.close()
        while True:
            ready = watcher.select(timeout=max(deadline - time.monotonic(), 0))
            if not ready:
                raise SelectionFallbackError(VERIFICATION_FALLBACK_SELECTOR_TIMEOUT)
            for key, _ in ready:
                if key.fileobj is stdout:
                    data = os.read(stdout.fileno(), _READ_CHUNK_BYTES)
                    if not data:
                        return b"".join(chunks)
                    received += len(data)
                    if received > VERIFICATION_SELECT_OUTPUT_MAX_BYTES:
                        raise SelectionFallbackError(VERIFICATION_FALLBACK_SELECTOR_OUTPUT_INVALID)
                    chunks.append(data)
                    continue
                try:
                    written += os.write(stdin.fileno(), payload[written : written + select.PIPE_BUF])
                except BrokenPipeError:
                    written = len(payload)
                if written >= len(payload):
                    watcher.unregister(stdin)
                    stdin.close()


def _lines_of(output: bytes) -> tuple[str, ...]:
    """The lines of ``output``: UTF-8 text split at newlines only, blank lines dropped, every other line as it is.

    Raises:
        SelectionFallbackError: The output is not UTF-8, or a line holds a NUL, which no argument can.
    """
    try:
        text = output.decode("utf-8")
    except UnicodeDecodeError:
        raise SelectionFallbackError(VERIFICATION_FALLBACK_SELECTOR_OUTPUT_INVALID) from None
    if "\0" in text:
        raise SelectionFallbackError(VERIFICATION_FALLBACK_SELECTOR_OUTPUT_INVALID)
    lines = tuple(line for line in text.split("\n") if line.strip())
    if not lines:
        raise SelectionFallbackError(VERIFICATION_FALLBACK_SELECTOR_EMPTY)
    return lines


def run_selector(selector: str, *, cwd: Path, paths: Sequence[str], timeout_seconds: float) -> tuple[str, ...]:
    """The lines that ``selector`` prints for the changed ``paths``.

    Args:
        selector: The declared command line, split by shell quoting rules and run without a shell.
        cwd: The checkout the selector runs in; a relative executable resolves there.
        paths: The changed paths, relative to the repository root; each is one line of the selector's standard input.
        timeout_seconds: The bound on the whole run of the selector, input and output included.

    Returns:
        The non-blank lines of its output, in order.

    Raises:
        SelectionFallbackError: A path holds a newline, or the selector cannot start, exits non-zero, outlives its
            bound, prints more than the cap, prints no line, or prints text that is not UTF-8 or holds a NUL.
        KeyboardInterrupt: Raised again after the selector's group was stopped.
    """
    if any("\n" in path for path in paths):
        raise SelectionFallbackError(VERIFICATION_FALLBACK_CHANGED_PATHS_UNAVAILABLE)
    deadline = time.monotonic() + timeout_seconds
    try:
        process = subprocess.Popen(
            shlex.split(selector),
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except (OSError, ValueError):
        raise SelectionFallbackError(VERIFICATION_FALLBACK_SELECTOR_START_FAILED) from None
    try:
        output = _exchange(process, "".join(f"{path}\n" for path in paths).encode("utf-8"), deadline)
        try:
            exit_code = process.wait(timeout=max(deadline - time.monotonic(), 0))
        except subprocess.TimeoutExpired:
            raise SelectionFallbackError(VERIFICATION_FALLBACK_SELECTOR_TIMEOUT) from None
    except BaseException:
        _stop_group(process)
        raise
    finally:
        for pipe in (cast("IO[bytes]", process.stdin), cast("IO[bytes]", process.stdout)):
            pipe.close()
    if exit_code != 0:
        raise SelectionFallbackError(VERIFICATION_FALLBACK_SELECTOR_FAILED)
    return _lines_of(output)
