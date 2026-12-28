"""Single flight across real ``devbench run-verification`` processes: shared runs, overlapping keys, a killed runner."""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from test_verification.conftest import (
    FIRST_UNIT,
    WAIT_SECONDS,
    VerificationWorkspace,
    executions,
    sh,
    stop_the_group_if_it_is_ours,
    wait_for,
)

Prepared = Callable[..., VerificationWorkspace]

ARRIVAL_ENVIRONMENT_VARIABLE = "VERIFICATION_TEST_ARRIVED"
MARKER = re.compile(
    r"\[VERIFICATION_RUN\] key=(?P<key>[0-9a-f]{12}) tier=(?P<tier>\w+) result=(?P<result>\w+)"
    r" duration=(?P<duration>[\d.]+)s cached=(?P<cached>true|false) waited=(?P<waited>[\d.]+)s"
)
# The real command line tool, except that it creates a file when it reaches the lock, so a test can tell that it waits.
ANNOUNCE_THE_LOCK_THEN_RUN_THE_CLI = f"""
import os, sys
from pathlib import Path
from devbench import cli
from devbench.verification import service

take_the_lock = service.acquire_flock

def announce_then_take_the_lock(*args, **kwargs):
    Path(os.environ["{ARRIVAL_ENVIRONMENT_VARIABLE}"]).touch()
    return take_the_lock(*args, **kwargs)

service.acquire_flock = announce_then_take_the_lock
sys.argv = ["devbench", *sys.argv[1:]]
sys.exit(cli.main())
"""


def start_cli(prepared: VerificationWorkspace, *args: str, arrived: Path | None = None) -> subprocess.Popen[str]:
    """Start ``devbench <args>`` as a process; with ``arrived``, it creates that file when it reaches the lock."""
    env = dict(prepared.workspace.env)
    command = [sys.executable, "-m", "devbench", *args]
    if arrived is not None:
        env[ARRIVAL_ENVIRONMENT_VARIABLE] = str(arrived)
        command = [sys.executable, "-c", ANNOUNCE_THE_LOCK_THEN_RUN_THE_CLI, *args]
    return subprocess.Popen(
        command,
        env=env,
        cwd=prepared.workspace.root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


@contextlib.contextmanager
def running(*processes: subprocess.Popen[str]) -> Iterator[None]:
    """Make sure that no process this test started outlives it."""
    try:
        yield
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait()
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()


def wait_until_exists(path: Path) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(0.02)


def finish(process: subprocess.Popen[str]) -> tuple[int, str]:
    stdout, stderr = process.communicate(timeout=WAIT_SECONDS * 2)
    assert process.returncode is not None
    return process.returncode, stdout + stderr


def markers(prepared: VerificationWorkspace) -> list[re.Match[str]]:
    return [match for line in prepared.comments.splitlines() if (match := MARKER.search(line))]


def test_two_processes_on_one_key_execute_the_command_once(make_workspace: Prepared, tmp_path: Path) -> None:
    counter = tmp_path / "counter"
    started = tmp_path / "started"
    release = tmp_path / "release"
    arrived = tmp_path / "arrived"
    prepared = make_workspace(full=[sh(f"echo run >> {counter}; touch {started}; {wait_for(release)} && sleep 0.4")])
    args = ("run-verification", FIRST_UNIT, "--tier", "full")
    first = start_cli(prepared, *args)
    with running(first):
        wait_until_exists(started)
        second = start_cli(prepared, *args, arrived=arrived)
        with running(second):
            wait_until_exists(arrived)
            release.touch()
            first_code, first_output = finish(first)
            second_code, second_output = finish(second)

    assert (first_code, second_code) == (0, 0), first_output + second_output
    assert executions(counter) == 1
    (key_directory,) = prepared.key_directories()
    assert sorted(path.name for path in key_directory.glob("*.json")) == ["0001.json"]
    outputs = [first_output, second_output]
    assert all("verification: pass" in output and f"key: {key_directory.name[:12]}" in output for output in outputs)
    ran, shared = markers(prepared)
    assert (ran["key"], ran["result"]) == (shared["key"], shared["result"]) == (key_directory.name[:12], "pass")
    assert (ran["cached"], shared["cached"]) == ("false", "false")
    assert max(float(ran["waited"]), float(shared["waited"])) >= 0.3


def test_two_keys_run_at_the_same_time(make_workspace: Prepared, tmp_path: Path) -> None:
    started_fast = tmp_path / "started-fast"
    started_full = tmp_path / "started-full"
    prepared = make_workspace(
        fast=[sh(f"touch {started_fast}; {wait_for(started_full)}")],
        full=[sh(f"touch {started_full}; {wait_for(started_fast)}")],
    )
    fast = start_cli(prepared, "run-verification", FIRST_UNIT, "--tier", "fast")
    full = start_cli(prepared, "run-verification", FIRST_UNIT, "--tier", "full")
    with running(fast, full):
        results = [finish(fast), finish(full)]

    assert [code for code, _ in results] == [0, 0], results
    assert len(prepared.key_directories()) == 2


def read_process_group(marker_path: Path) -> int:
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        group = json.loads(marker_path.read_text(encoding="utf-8"))["process_group"]
        if group is not None:
            return int(group)
        assert time.monotonic() < deadline, "the runner never recorded the process group"
        time.sleep(0.02)


def test_a_killed_runner_leaves_no_pass_and_the_next_caller_recovers(make_workspace: Prepared, tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    started = tmp_path / "started"
    leave_a_child_the_first_time = sh(
        f"echo run >> {runs}; if [ $(wc -l < {runs}) -eq 1 ]; then sleep {WAIT_SECONDS} & touch {started}; wait; fi"
    )
    prepared = make_workspace(full=[leave_a_child_the_first_time])
    args = ("run-verification", FIRST_UNIT, "--tier", "full")
    runner = start_cli(prepared, *args)
    group = 0
    try:
        with running(runner):
            wait_until_exists(started)
            (key_directory,) = prepared.key_directories()
            group = read_process_group(key_directory / "running.json")
            os.kill(runner.pid, signal.SIGKILL)
            runner.wait(timeout=WAIT_SECONDS)

        assert runner.returncode == -signal.SIGKILL
        assert list(key_directory.glob("0*.json")) == []
        assert (key_directory / "running.json").exists()

        recovered = prepared.workspace.run(*args)

        assert recovered.exit_code == 0, recovered.stderr
        reaped, passed = (
            json.loads(path.read_text(encoding="utf-8")) for path in sorted(key_directory.glob("0*.json"))
        )
        assert (reaped["result"], reaped["abort_reason"], reaped["orphan_possible"]) == ("aborted", "runner_died", True)
        assert passed["result"] == "pass"
        assert not (key_directory / "running.json").exists()
        assert executions(runs) == 2
        assert markers(prepared)[-1]["waited"] == "0.0"
    finally:
        if group:
            stop_the_group_if_it_is_ours(group, str(runs))


def test_the_cleanup_leaves_a_group_alone_when_its_leader_is_another_command(
    process_is_running: Callable[[int], bool],
) -> None:
    stranger = subprocess.Popen(["sleep", str(WAIT_SECONDS)], start_new_session=True)
    try:
        stop_the_group_if_it_is_ours(stranger.pid, "a-text-no-other-command-line-holds")

        assert process_is_running(stranger.pid)
    finally:
        stranger.kill()
        stranger.wait()


def test_the_cleanup_kills_a_group_whose_leader_holds_the_token() -> None:
    token = "a-text-only-this-test-puts-on-a-command-line"
    ours = subprocess.Popen(["sh", "-c", f"sleep {WAIT_SECONDS}; true", token], start_new_session=True)
    try:
        stop_the_group_if_it_is_ours(ours.pid, token)

        assert ours.wait(timeout=WAIT_SECONDS) == -signal.SIGKILL
    finally:
        if ours.poll() is None:
            ours.kill()
            ours.wait()


def test_a_caller_that_only_waits_ends_on_sigterm_and_leaves_the_run_alone(
    make_workspace: Prepared, tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    started = tmp_path / "started"
    release = tmp_path / "release"
    arrived = tmp_path / "arrived"
    prepared = make_workspace(full=[sh(f"echo run >> {counter}; touch {started}; {wait_for(release)}")])
    args = ("run-verification", FIRST_UNIT, "--tier", "full")
    runner = start_cli(prepared, *args)
    with running(runner):
        wait_until_exists(started)
        waiter = start_cli(prepared, *args, arrived=arrived)
        with running(waiter):
            wait_until_exists(arrived)
            waiter.send_signal(signal.SIGTERM)
            waiter_code, waiter_output = finish(waiter)
            assert runner.poll() is None
            release.touch()
            runner_code, runner_output = finish(runner)

    assert waiter_code == -signal.SIGINT, waiter_output
    assert runner_code == 0, runner_output
    assert executions(counter) == 1
    (key_directory,) = prepared.key_directories()
    (record,) = (json.loads(path.read_text(encoding="utf-8")) for path in key_directory.glob("0*.json"))
    assert (record["result"], record["abort_reason"]) == ("pass", None)
    assert len(markers(prepared)) == 1
