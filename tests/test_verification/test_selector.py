"""The selector: real child processes, the contract of what it reads and prints, and every way it can fail.

A selector reads the changed paths on standard input and prints one selector per line. It runs without a shell, in
the checkout, in a process group of its own, so that a timeout, too much output or an interrupt stops the whole
group. Every failure is a named reason that sends the request to the full tier; none quotes what the selector printed.
The two timeout tests wait one second and half a second. Every other wait is for a file a child writes, bounded by
``wait_until_exists`` (30 seconds, then an assertion), or ends when the child exits or is killed.
"""

from __future__ import annotations

import os
import shlex
import stat
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from test_verification.conftest import sh, wait_until_exists

from devbench import constants
from devbench.verification import selector
from devbench.verification.runner import RunOutcome, run_commands
from devbench.verification.selector import SelectionFallbackError, run_selector, substitute, takes_selection

CAP = constants.VERIFICATION_SELECT_OUTPUT_MAX_BYTES
TIME_BOUND = 30
# The most bytes one argument of a command may hold on Linux (32 pages of 4096 bytes); macOS has no such limit.
LINUX_MAX_ARGUMENT_BYTES = 131072
FALLBACKS = {
    "failed": constants.VERIFICATION_FALLBACK_SELECTOR_FAILED,
    "timeout": constants.VERIFICATION_FALLBACK_SELECTOR_TIMEOUT,
    "start": constants.VERIFICATION_FALLBACK_SELECTOR_START_FAILED,
    "invalid": constants.VERIFICATION_FALLBACK_SELECTOR_OUTPUT_INVALID,
    "empty": constants.VERIFICATION_FALLBACK_SELECTOR_EMPTY,
    "paths": constants.VERIFICATION_FALLBACK_CHANGED_PATHS_UNAVAILABLE,
}
AWKWARD_LINES = ["; touch x", "--co", 'it\'s "q" $(id)', "a b", "-leading-dash", "back\\slash", "*.py"]


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    directory = tmp_path / "checkout"
    directory.mkdir()
    return directory


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[subprocess.Popen[bytes]]:
    """Every process started through ``subprocess.Popen`` while the test runs, in order."""
    real = subprocess.Popen
    created: list[subprocess.Popen[bytes]] = []

    def spy(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        process: subprocess.Popen[bytes] = real(*args, **kwargs)
        created.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", spy)
    return created


def select(
    checkout: Path, command: str, paths: Sequence[str] = ("src/app.py",), timeout: float = TIME_BOUND
) -> tuple[str, ...]:
    return run_selector(command, cwd=checkout, paths=paths, timeout_seconds=timeout)


def reason_of(checkout: Path, command: str, **kwargs: Any) -> str:
    with pytest.raises(SelectionFallbackError) as raised:
        select(checkout, command, **kwargs)
    return raised.value.reason


def test_the_lines_the_selector_prints_are_the_selection_in_order(checkout: Path) -> None:
    assert select(checkout, sh("echo tests/one; echo tests/two; echo tests/three")) == (
        "tests/one",
        "tests/two",
        "tests/three",
    )


def test_blank_lines_are_dropped_and_every_other_line_is_kept_exactly(checkout: Path) -> None:
    printed = "\\n\\n  padded line  \\n\\n   \\n\\t\\n\\nlast"

    assert select(checkout, sh(f"printf '{printed}'")) == ("  padded line  ", "last")


def test_lines_end_at_a_newline_only_and_a_carriage_return_stays_in_the_line(checkout: Path) -> None:
    assert select(checkout, sh("printf 'one\\r\\ntwo\\013three\\014\\n'")) == ("one\r", "two\x0bthree\x0c")


def test_the_selector_reads_the_changed_paths_one_per_line_each_ended_by_a_newline(
    checkout: Path, tmp_path: Path
) -> None:
    copy = tmp_path / "stdin-copy"
    paths = ["src/app.py", "docs/a b.md", " leading.txt", "deleted/file.txt"]

    select(checkout, sh(f"cat > {copy}; echo tests/one"), paths)

    assert copy.read_bytes() == b"src/app.py\ndocs/a b.md\n leading.txt\ndeleted/file.txt\n"


def test_no_changed_path_is_empty_input_and_the_answer_of_the_selector_decides(checkout: Path, tmp_path: Path) -> None:
    copy = tmp_path / "stdin-copy"

    assert select(checkout, sh(f"cat > {copy}; echo tests/all"), []) == ("tests/all",)

    assert copy.read_bytes() == b""


def test_paths_larger_than_a_pipe_reach_a_selector_that_reads_them_all(checkout: Path) -> None:
    paths = [f"packages/module-{number:05}/source.py" for number in range(20000)]

    assert select(checkout, sh("wc -l | tr -d ' '"), paths) == ("20000",)


def test_a_selector_that_never_reads_its_input_does_not_block_the_run(checkout: Path) -> None:
    paths = [f"packages/module-{number:05}/source.py" for number in range(20000)]

    assert select(checkout, sh("echo tests/one"), paths) == ("tests/one",)


def test_the_selector_runs_in_the_checkout_and_a_relative_executable_resolves_there(checkout: Path) -> None:
    script = checkout / "tools" / "select"
    script.parent.mkdir()
    script.write_text('#!/bin/sh\npwd -P\necho "tests/$(basename "$(pwd -P)")"\n', encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)

    assert select(checkout, "./tools/select") == (str(checkout.resolve()), "tests/checkout")


def test_the_selector_is_run_without_a_shell_so_its_text_is_arguments_and_not_commands(checkout: Path) -> None:
    marker = checkout / "shell-ran"

    answer = select(checkout, "echo tests/one ; touch shell-ran")

    assert answer == ("tests/one ; touch shell-ran",)
    assert not marker.exists()


def test_the_selector_has_its_own_process_group(checkout: Path) -> None:
    reporter = shlex.join([sys.executable, "-c", "import os; print(os.getpgrp()); print(os.getpid())"])

    group, pid = select(checkout, reporter)

    assert group == pid
    assert int(group) != os.getpgrp()


def test_a_selector_standard_error_is_discarded(checkout: Path, capfd: pytest.CaptureFixture[str]) -> None:
    assert select(checkout, sh("echo leaked >&2; echo tests/one")) == ("tests/one",)

    assert "leaked" not in capfd.readouterr().err


def test_a_group_whose_leader_was_already_reaped_is_not_signalled() -> None:
    process = subprocess.Popen(["true"], start_new_session=True)
    process.wait()

    with mock.patch.object(selector.os, "killpg") as killpg:
        selector._stop_group(process)

    killpg.assert_not_called()


@pytest.mark.parametrize("command", ["echo tests/one", "sh -c 'echo tests/one'"], ids=["bare", "quoted"])
def test_a_selector_is_split_by_shell_quoting_rules(checkout: Path, command: str) -> None:
    assert select(checkout, command) == ("tests/one",)


@pytest.mark.parametrize(
    ("script", "reason"),
    [
        ("echo tests/one; exit 3", FALLBACKS["failed"]),
        ("exit 1", FALLBACKS["failed"]),
        ("echo partial; echo broken >&2; kill -9 $$", FALLBACKS["failed"]),
        ("exit 0", FALLBACKS["empty"]),
        ("echo; echo '   '; printf '\\n\\t\\n'", FALLBACKS["empty"]),
        ("printf 'caf\\351\\n'", FALLBACKS["invalid"]),
        ("printf 'tests/one\\n\\377\\376\\n'", FALLBACKS["invalid"]),
        ("printf 'tests/one\\n\\0tests/two\\n'", FALLBACKS["invalid"]),
        ("printf 'tests/on\\0e\\n'", FALLBACKS["invalid"]),
    ],
    ids=[
        "non-zero-with-output",
        "non-zero",
        "killed",
        "no-output",
        "blank-lines-only",
        "not-utf8-latin1",
        "not-utf8-bytes",
        "nul-at-the-start-of-a-line",
        "nul-inside-a-line",
    ],
)
def test_each_way_a_selector_can_fail_has_its_own_reason(checkout: Path, script: str, reason: str) -> None:
    assert reason_of(checkout, sh(script)) == reason


@pytest.mark.parametrize("command", ["no-such-selector-tool", "./missing-here", "./not-executable"])
def test_a_selector_that_cannot_start_is_a_start_failure(checkout: Path, command: str) -> None:
    (checkout / "not-executable").write_text("#!/bin/sh\necho tests/one\n", encoding="utf-8")

    assert reason_of(checkout, command) == FALLBACKS["start"]


def test_a_selector_that_is_not_a_command_line_is_a_start_failure(checkout: Path) -> None:
    assert reason_of(checkout, "echo 'unterminated") == FALLBACKS["start"]


def test_a_nul_in_the_selector_text_is_a_start_failure_and_not_a_crash(checkout: Path) -> None:
    assert reason_of(checkout, "echo a\0b") == FALLBACKS["start"]


def test_a_changed_path_with_a_newline_is_unavailable_and_the_selector_is_never_started(
    checkout: Path, started: list[subprocess.Popen[bytes]]
) -> None:
    assert reason_of(checkout, sh("echo tests/one"), paths=["fine.py", "two\nlines.py"]) == FALLBACKS["paths"]

    assert started == []


def test_no_reason_or_message_holds_what_the_selector_printed(checkout: Path) -> None:
    printed = "leak" * 4

    with pytest.raises(SelectionFallbackError) as raised:
        select(checkout, sh(f"echo {printed}; echo {printed} >&2; exit 2"))

    assert raised.value.reason == FALLBACKS["failed"]
    assert printed not in f"{raised.value!s} {raised.value!r} {raised.value.args}"
    assert str(raised.value) == FALLBACKS["failed"]


def test_output_of_exactly_the_cap_is_accepted_and_one_byte_more_is_not(checkout: Path) -> None:
    exactly = sh(f"yes xxxxxxx | head -c {CAP}")
    one_more = sh(f"yes xxxxxxx | head -c {CAP + 1}")

    assert len(select(checkout, exactly)) == CAP // 8
    assert reason_of(checkout, one_more) == FALLBACKS["invalid"]


def background_then_wait(command: str, pid_file: Path) -> str:
    """A selector that starts ``command`` in the background, records its pid in ``pid_file`` and waits for it.

    The pid is written to a file of another name and moved, so a reader never sees a file that is still empty.
    """
    return sh(f"{command} & echo $! > {pid_file}.tmp; mv {pid_file}.tmp {pid_file}; wait")


def flood_once_its_pid_is_recorded(pid_file: Path) -> str:
    """A selector whose child records its own pid in ``pid_file`` and only then becomes an endless flood of output.

    The cap stops the whole group at the first output past the limit, so no output may come before the pid is there,
    however late the shell is scheduled. The pid is written to a file of another name and moved, so a reader never
    sees a file that is still empty.
    """
    child = f"echo $$ > {pid_file}.tmp; mv {pid_file}.tmp {pid_file}; exec yes xxxxxxx"
    return sh(f"{sh(child)} & wait")


def test_output_past_the_cap_stops_a_selector_that_would_never_end(
    checkout: Path,
    tmp_path: Path,
    started: list[subprocess.Popen[bytes]],
    process_is_running: Callable[[int], bool],
) -> None:
    child_pid_file = tmp_path / "child.pid"

    reason = reason_of(checkout, flood_once_its_pid_is_recorded(child_pid_file))

    (process,) = started
    wait_until_exists(child_pid_file)
    assert reason == FALLBACKS["invalid"]
    assert process.returncode is not None
    assert not process_is_running(int(child_pid_file.read_text(encoding="utf-8")))


def test_a_selector_that_outlives_its_time_bound_is_stopped_with_its_own_child(
    checkout: Path, tmp_path: Path, started: list[subprocess.Popen[bytes]], process_is_running: Callable[[int], bool]
) -> None:
    child_pid_file = tmp_path / "child.pid"

    reason = reason_of(checkout, background_then_wait(f"sleep {TIME_BOUND}", child_pid_file), timeout=1)

    (process,) = started
    wait_until_exists(child_pid_file)
    assert reason == FALLBACKS["timeout"]
    assert process.returncode is not None
    assert not process_is_running(int(child_pid_file.read_text(encoding="utf-8")))


def test_a_selector_that_closes_its_output_and_keeps_running_is_stopped_at_its_time_bound(
    checkout: Path, tmp_path: Path, started: list[subprocess.Popen[bytes]], process_is_running: Callable[[int], bool]
) -> None:
    child_pid_file = tmp_path / "child.pid"
    command = sh(
        f"exec >&-; sleep {TIME_BOUND} & echo $! > {child_pid_file}.tmp; mv {child_pid_file}.tmp {child_pid_file}; wait"
    )

    reason = reason_of(checkout, command, timeout=0.5)

    (process,) = started
    wait_until_exists(child_pid_file)
    assert reason == FALLBACKS["timeout"]
    assert process.returncode is not None
    assert not process_is_running(int(child_pid_file.read_text(encoding="utf-8")))


def test_an_interrupt_while_waiting_stops_the_whole_group_and_is_raised_again(
    checkout: Path,
    tmp_path: Path,
    started: list[subprocess.Popen[bytes]],
    process_is_running: Callable[[int], bool],
) -> None:
    child_pid_file = tmp_path / "child.pid"

    def interrupt_once_the_selector_runs(*args: object, **kwargs: object) -> list[object]:
        wait_until_exists(child_pid_file)
        raise KeyboardInterrupt

    with (
        mock.patch.object(selector.selectors.DefaultSelector, "select", interrupt_once_the_selector_runs),
        pytest.raises(KeyboardInterrupt),
    ):
        select(checkout, background_then_wait(f"sleep {TIME_BOUND}", child_pid_file))

    (process,) = started
    assert process.returncode is not None
    assert not process_is_running(int(child_pid_file.read_text(encoding="utf-8")))


def run_command_line(command: str, cwd: Path, log: Path) -> RunOutcome:
    """Run ``command`` as a declared command of a tier runs, and return how it ended."""
    return run_commands(
        [command],
        cwd=cwd,
        log_path=log,
        timeout_seconds=TIME_BOUND,
        kill_grace_seconds=1,
        on_process_group=lambda group: None,
    )


def test_the_lines_reach_a_command_as_arguments_of_their_own_and_nothing_runs(checkout: Path, tmp_path: Path) -> None:
    command = substitute("printf '[%s]\\n' {selected}", AWKWARD_LINES)
    log = tmp_path / "log"

    outcome = run_command_line(command, checkout, log)

    assert outcome.result == "pass"
    assert log.read_text(encoding="utf-8").splitlines() == [f"[{line}]" for line in AWKWARD_LINES]
    assert not (checkout / "x").exists()


def test_substitution_replaces_the_whole_token_and_joins_the_arguments_with_quoting() -> None:
    assert substitute("check-tool -- {selected} --done", ["a b", "c"]) == "check-tool -- 'a b' c --done"
    assert substitute("check-tool '{selected}'", ["one", "two"]) == "check-tool one two"
    assert shlex.split(substitute("check-tool {selected}", AWKWARD_LINES)) == ["check-tool", *AWKWARD_LINES]


def test_a_command_without_the_placeholder_is_returned_exactly_as_declared() -> None:
    declared = "sh -c  'echo   two  spaces'   # not re-joined"

    assert substitute(declared, ["a"]) == declared


def test_the_placeholder_is_recognised_as_a_whole_argument_only() -> None:
    assert takes_selection("check-tool {selected}")
    assert takes_selection("check-tool '{selected}' --flag")
    assert takes_selection('check-tool "{selected}"')
    assert not takes_selection("check-tool --only={selected}")
    assert not takes_selection("check-tool selected")
    assert not takes_selection("check-tool '{selected} more'")


def test_the_cap_leaves_every_substituted_command_room_under_the_limits_of_starting_one(
    checkout: Path, tmp_path: Path
) -> None:
    one_line_of_quotes = "'" * (CAP - 1)
    command = substitute("true {selected}", [one_line_of_quotes])

    outcome = run_command_line(command, checkout, tmp_path / "log")

    assert shlex.split(command)[1] == one_line_of_quotes
    assert (outcome.result, outcome.exit_code) == ("pass", 0)
    assert os.sysconf("SC_ARG_MAX") // 2 > CAP + 1024
    assert CAP < LINUX_MAX_ARGUMENT_BYTES
