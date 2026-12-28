"""The runner: declared commands in order, in their own process group, bounded, killed whole, logged to disk."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from suite_support import scrubbed_child_env
from test_verification.conftest import sh

from devbench.verification.runner import RunOutcome, group_is_alive, raise_on_termination, run_commands

WAIT_SECONDS = 30
LONG_LIVED_SECONDS = 20
# A command that reads standard input, run by `run_commands` in a process of its own whose standard input is a pipe.
RUN_IN_A_PROCESS_WITH_AN_OPEN_INPUT = """
import sys
from pathlib import Path

from devbench.verification.runner import run_commands

log, command, timeout = Path(sys.argv[1]), sys.argv[2], float(sys.argv[3])
outcome = run_commands(
    [command],
    cwd=log.parent,
    log_path=log,
    timeout_seconds=timeout,
    kill_grace_seconds=1,
    on_process_group=lambda group: None,
)
print(outcome.result)
"""


def ignore_group(group: int) -> None:
    return None


def run(
    tmp_path: Path,
    commands: list[str],
    *,
    timeout: float = WAIT_SECONDS,
    grace: float = 5,
    on_group: Callable[[int], None] = ignore_group,
) -> RunOutcome:
    return run_commands(
        commands,
        cwd=tmp_path,
        log_path=tmp_path / "run.log",
        timeout_seconds=timeout,
        kill_grace_seconds=grace,
        on_process_group=on_group,
    )


def assert_stopped_promptly(started: float) -> None:
    """A group that was killed stops long before its child would have ended by itself."""
    assert time.monotonic() - started < LONG_LIVED_SECONDS / 2


def wait_for_file(path: Path) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(0.02)


def read_pid(path: Path) -> int:
    wait_for_file(path)
    deadline = time.monotonic() + WAIT_SECONDS
    while not (text := path.read_text(encoding="utf-8").strip()):
        assert time.monotonic() < deadline, f"{path} stayed empty"
        time.sleep(0.02)
    return int(text)


def wait_until_the_child_exists(tmp_path: Path) -> Callable[[int], None]:
    def wait(group: int) -> None:
        read_pid(tmp_path / "child.pid")
        read_pid(tmp_path / "leader.pid")

    return wait


def leave_a_long_lived_child(tmp_path: Path, *, ignore_terminate: bool = False) -> str:
    trap = "trap '' TERM; " if ignore_terminate else ""
    script = f"{trap}sleep {LONG_LIVED_SECONDS} & echo $! > {tmp_path}/child.pid; echo $$ > {tmp_path}/leader.pid; wait"
    return sh(script)


def test_commands_run_in_order_and_the_log_is_on_disk(tmp_path: Path) -> None:
    outcome = run(tmp_path, ["sh -c 'echo one'", "sh -c 'echo two >&2'", "sh -c 'echo three'"])

    assert outcome == RunOutcome(result="pass", abort_reason=None, exit_code=0, failed_command_index=None)
    assert (tmp_path / "run.log").read_text(encoding="utf-8") == "one\ntwo\nthree\n"


def test_a_failure_stops_the_tier_and_names_the_failed_command(tmp_path: Path) -> None:
    outcome = run(tmp_path, ["sh -c 'echo first'", "sh -c 'echo second; exit 3'", f"touch {tmp_path}/never"])

    assert outcome == RunOutcome(result="fail", abort_reason=None, exit_code=3, failed_command_index=1)
    assert (tmp_path / "run.log").read_text(encoding="utf-8") == "first\nsecond\n"
    assert not (tmp_path / "never").exists()


def test_the_working_directory_is_the_checkout(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    outcome = run_commands(
        ["pwd"],
        cwd=checkout,
        log_path=tmp_path / "run.log",
        timeout_seconds=WAIT_SECONDS,
        kill_grace_seconds=5,
        on_process_group=ignore_group,
    )

    assert outcome.result == "pass"
    assert (tmp_path / "run.log").read_text(encoding="utf-8").strip() == str(checkout.resolve())


def test_a_missing_executable_is_a_failure_with_the_error_in_the_log(tmp_path: Path) -> None:
    outcome = run(tmp_path, ["sh -c 'echo ok'", "no-such-executable-for-this-test --flag"])

    assert outcome == RunOutcome(result="fail", abort_reason=None, exit_code=127, failed_command_index=1)
    assert "no-such-executable-for-this-test" in (tmp_path / "run.log").read_text(encoding="utf-8")


def test_each_command_is_reported_with_the_process_group_it_leads(tmp_path: Path) -> None:
    groups: list[int] = []

    run(
        tmp_path,
        [f"sh -c 'echo $$ > {tmp_path}/first.pid'", f"sh -c 'echo $$ > {tmp_path}/second.pid'"],
        on_group=groups.append,
    )

    assert groups == [read_pid(tmp_path / "first.pid"), read_pid(tmp_path / "second.pid")]


def test_a_timeout_kills_the_whole_group_and_records_aborted(
    tmp_path: Path, process_is_running: Callable[[int], bool]
) -> None:
    started = time.monotonic()

    outcome = run(
        tmp_path, [leave_a_long_lived_child(tmp_path)], timeout=1, on_group=wait_until_the_child_exists(tmp_path)
    )

    assert outcome == RunOutcome(result="aborted", abort_reason="timeout", exit_code=None, failed_command_index=None)
    assert_stopped_promptly(started)
    assert not process_is_running(read_pid(tmp_path / "leader.pid"))
    assert not process_is_running(read_pid(tmp_path / "child.pid"))


def test_a_child_that_ignores_terminate_is_killed_after_the_grace(
    tmp_path: Path, process_is_running: Callable[[int], bool]
) -> None:
    started = time.monotonic()

    outcome = run(
        tmp_path,
        [leave_a_long_lived_child(tmp_path, ignore_terminate=True)],
        timeout=1,
        grace=0.3,
        on_group=wait_until_the_child_exists(tmp_path),
    )

    assert outcome.abort_reason == "timeout"
    assert time.monotonic() - started >= 1 + 0.3 - 0.05
    assert_stopped_promptly(started)
    assert not process_is_running(read_pid(tmp_path / "leader.pid"))
    assert not process_is_running(read_pid(tmp_path / "child.pid"))


def test_a_command_gets_its_terminate_signal_before_the_kill(tmp_path: Path) -> None:
    script = f"trap 'touch {tmp_path}/terminated; exit 0' TERM; touch {tmp_path}/ready; while true; do sleep 0.1; done"

    outcome = run(tmp_path, [sh(script)], timeout=1, on_group=lambda group: wait_for_file(tmp_path / "ready"))

    assert outcome == RunOutcome(result="aborted", abort_reason="timeout", exit_code=None, failed_command_index=None)
    assert (tmp_path / "terminated").exists()


def test_a_command_that_reads_standard_input_sees_the_end_of_it_at_once(tmp_path: Path) -> None:
    command = sh("read line; echo end-of-input-seen")
    probe_output = tmp_path / "probe.out"
    arguments = [str(tmp_path / "run.log"), command, str(WAIT_SECONDS * 2)]
    with probe_output.open("w", encoding="utf-8") as sink:
        probe = subprocess.Popen(
            [sys.executable, "-c", RUN_IN_A_PROCESS_WITH_AN_OPEN_INPUT, *arguments],
            env=scrubbed_child_env(os.environ),
            stdin=subprocess.PIPE,
            stdout=sink,
            stderr=subprocess.STDOUT,
        )
    try:
        # The pipe stays open and is never written to: only a command with its own input can see the end of it.
        probe.wait(timeout=WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        pytest.fail("the command waited for the input of the process that ran it")
    finally:
        assert probe.stdin is not None
        probe.stdin.close()
        probe.kill()
        probe.wait()

    assert probe_output.read_text(encoding="utf-8").strip() == "pass"
    assert (tmp_path / "run.log").read_text(encoding="utf-8") == "end-of-input-seen\n"


def test_the_timeout_bounds_the_whole_tier_not_each_command(tmp_path: Path) -> None:
    outcome = run(tmp_path, ["sleep 0.7", "sleep 0.7"], timeout=1)

    assert outcome.result == "aborted"
    assert outcome.abort_reason == "timeout"


@pytest.mark.parametrize("sent", [signal.SIGTERM, signal.SIGINT], ids=["sigterm", "sigint"])
def test_a_termination_signal_records_interrupted_and_kills_the_group(
    tmp_path: Path, sent: signal.Signals, process_is_running: Callable[[int], bool]
) -> None:
    def deliver_once_the_command_runs() -> None:
        read_pid(tmp_path / "leader.pid")
        os.kill(os.getpid(), sent)

    sender = threading.Thread(target=deliver_once_the_command_runs)
    started = time.monotonic()
    sender.start()
    try:
        with raise_on_termination():
            outcome = run(tmp_path, [leave_a_long_lived_child(tmp_path)])
    finally:
        sender.join(timeout=WAIT_SECONDS)

    assert outcome == RunOutcome(
        result="aborted", abort_reason="interrupted", exit_code=None, failed_command_index=None
    )
    assert_stopped_promptly(started)
    assert not process_is_running(read_pid(tmp_path / "leader.pid"))
    assert not process_is_running(read_pid(tmp_path / "child.pid"))


def test_the_termination_handlers_are_installed_inside_the_block_and_restored_after() -> None:
    before = {sent: signal.getsignal(sent) for sent in (signal.SIGTERM, signal.SIGINT)}

    with raise_on_termination():
        inside = {sent: signal.getsignal(sent) for sent in before}
        assert all(handler not in (None, signal.SIG_DFL, signal.SIG_IGN) for handler in inside.values())
        assert all(inside[sent] is not before[sent] for sent in before)

    assert {sent: signal.getsignal(sent) for sent in before} == before


def test_any_other_exception_kills_the_group_and_propagates(
    tmp_path: Path, process_is_running: Callable[[int], bool]
) -> None:
    def fail_after_the_command_started(group: int) -> None:
        wait_until_the_child_exists(tmp_path)(group)
        raise RuntimeError("the bookkeeping failed")

    started = time.monotonic()

    with pytest.raises(RuntimeError, match="the bookkeeping failed"):
        run(tmp_path, [leave_a_long_lived_child(tmp_path)], on_group=fail_after_the_command_started)

    assert_stopped_promptly(started)
    assert not process_is_running(read_pid(tmp_path / "leader.pid"))
    assert not process_is_running(read_pid(tmp_path / "child.pid"))


def test_a_group_that_belongs_to_another_user_counts_as_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(group: int, sent: int) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "killpg", refuse)

    assert group_is_alive(12345)


def test_a_group_with_no_members_is_not_alive() -> None:
    finished = subprocess.Popen(["true"], start_new_session=True)
    finished.wait()

    assert not group_is_alive(finished.pid)
