"""``run-tests`` as the reader of verification records: its arguments, the enabled path and the unchanged off path."""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import json
import os
import signal
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from test_verification import surfaces
from test_verification.conftest import (
    FIRST_UNIT,
    WAIT_SECONDS,
    VerificationWorkspace,
    block_of,
    count_to,
    executions,
    finish,
    markers,
    running,
    sh,
    start_cli,
    tail_of,
    unmerge_a_path,
    verification_section,
    wait_until_exists,
)
from test_verification.surfaces import REPO, CliResult

from devbench import cli
from devbench.config import TEST_TIMEOUT
from devbench.constants import VERIFICATION_REFETCH_HINT_TEMPLATE
from devbench.utils.locking import acquire_flock
from devbench.verification import service
from devbench.verification.service import VerificationOutcome
from devbench.verification.store import RecordStore

Prepared = Callable[..., VerificationWorkspace]
RunCli = Callable[..., CliResult]
USAGE = "usage: run-tests <unit-id> [--tier fast|full] [--no-cache]"
BLOCK_KEYS = ["verification", "tier", "key", "cached", "duration_seconds", "log"]
MAKEFILE = "test:\n\t@echo make test ran\n"
# The three ways a repository can be one that verification is off for: how to make the workspace, and the section of
# the config file that does it.
OFF_WORKSPACES: dict[str, dict[str, Any]] = {
    "no-section": {"section": False},
    "disabled-with-tiers": {"enabled": False, "fast": ["true"]},
    "disabled-for-the-repo": {"fast": ["true"], "repo_override": {"enabled": False}},
}
OFF_SECTIONS = {
    "no-section": "",
    "disabled-with-tiers": verification_section(enabled=False, full=["true"], fast=["true"], timeout=30),
    "disabled-for-the-repo": verification_section(
        enabled=True, full=["true"], fast=["true"], timeout=30, repo_override={"enabled": False}
    ),
}
VALID_FLAGS = [
    pytest.param(("--tier", "fast"), id="tier-fast"),
    pytest.param(("--no-cache",), id="no-cache"),
    pytest.param(("--no-cache", "--tier", "fast", "--tier", "full"), id="both-and-the-last-tier-wins"),
]
# What the arguments after the unit id can get wrong, and the reason the usage line is printed with.
INVALID_ARGUMENTS = [
    pytest.param(("x",), "run-tests needs exactly one <unit-id>", id="one-more-positional"),
    pytest.param(("x", "y"), "run-tests needs exactly one <unit-id>", id="two-more-positionals"),
    pytest.param(("--bogus",), "unknown flag for 'run-tests': '--bogus'", id="an-unknown-flag"),
    pytest.param(
        ("--result", "pass"), "unknown flag for 'run-tests': '--result'", id="a-flag-that-would-name-a-result"
    ),
    pytest.param(("--tier",), "--tier requires a value", id="tier-without-a-value"),
    pytest.param(("--tier", "full", "--tier"), "--tier requires a value", id="a-last-tier-without-a-value"),
    pytest.param(
        ("--tier", "medium"), "--tier must be one of ['fast', 'full'], got 'medium'", id="a-tier-that-is-not-one"
    ),
    pytest.param(
        ("--tier", "full", "--tier", "medium"),
        "--tier must be one of ['fast', 'full'], got 'medium'",
        id="the-last-tier-is-the-one-checked",
    ),
]


@contextlib.contextmanager
def forbid_any_process() -> Iterator[None]:
    """Fail the test when the command line tool runs a git command or starts the old suite run."""
    refuse = mock.Mock(side_effect=AssertionError("a process was started"))
    with mock.patch("devbench.cli.run_command", refuse), mock.patch("devbench.verification.state.run_command", refuse):
        yield


@pytest.mark.parametrize("state", ["no-section", "enabled"])
@pytest.mark.parametrize(("extra", "reason"), INVALID_ARGUMENTS)
def test_invalid_arguments_exit_2_with_the_usage_before_anything_else(
    make_workspace: Prepared, run_cli: RunCli, state: str, extra: tuple[str, ...], reason: str
) -> None:
    prepared = make_workspace(section=state == "enabled")

    with forbid_any_process():
        result = run_cli(prepared, "run-tests", FIRST_UNIT, *extra)

    assert (result.exit_code, result.stdout) == (2, "")
    assert result.stderr == f"ERROR: {reason}; {USAGE}\n"
    assert not (prepared.workspace.root / ".devbench").exists()
    assert markers(prepared) == []


@pytest.mark.parametrize("state", ["no-section", "enabled"])
def test_flags_without_a_unit_id_exit_2_with_the_usage(make_workspace: Prepared, run_cli: RunCli, state: str) -> None:
    prepared = make_workspace(section=state == "enabled")

    result = run_cli(prepared, "run-tests", "--tier", "full")

    assert (result.exit_code, result.stdout) == (2, "")
    assert result.stderr == f"ERROR: run-tests needs exactly one <unit-id>; {USAGE}\n"


# One argument that starts with a dash: it used to be taken for a unit id and to end in exit 1 as an unknown unit.
LONE_FLAGS = [
    pytest.param("-x", "unknown flag for 'run-tests': '-x'", id="a-short-flag"),
    pytest.param("--no-cache", "run-tests needs exactly one <unit-id>", id="no-cache"),
    pytest.param("--tier", "--tier requires a value", id="tier"),
]
# A flag in front of the unit id, and one behind it: the same call.
FLAG_POSITIONS = [
    pytest.param(("--no-cache", FIRST_UNIT), id="a-flag-before-the-id"),
    pytest.param((FIRST_UNIT, "--no-cache"), id="a-flag-after-the-id"),
]


@pytest.mark.parametrize("state", ["no-section", "enabled"])
@pytest.mark.parametrize(("flag", "reason"), LONE_FLAGS)
def test_a_lone_flag_exits_2_with_the_usage_and_not_1_as_an_unknown_unit(
    make_workspace: Prepared, run_cli: RunCli, state: str, flag: str, reason: str
) -> None:
    prepared = make_workspace(section=state == "enabled")

    with forbid_any_process():
        result = run_cli(prepared, "run-tests", flag)

    assert (result.exit_code, result.stdout) == (2, "")
    assert result.stderr == f"ERROR: {reason}; {USAGE}\n"
    assert not (prepared.workspace.root / ".devbench").exists()


@pytest.mark.parametrize("arguments", FLAG_POSITIONS)
def test_with_the_feature_off_a_flag_before_the_id_runs_the_old_body_as_one_after_it_does(
    make_workspace: Prepared, run_cli: RunCli, arguments: tuple[str, ...]
) -> None:
    prepared = make_workspace(section=False)
    answers = iter([(0, "", ""), (0, "suite output", "")])

    with mock.patch("devbench.cli.run_command", side_effect=lambda *a, **k: next(answers)):
        result = run_cli(prepared, "run-tests", *arguments)

    assert (result.exit_code, result.stdout, result.stderr) == (0, "suite output\n", "")


@pytest.mark.parametrize("arguments", FLAG_POSITIONS)
def test_with_the_feature_on_a_flag_before_the_id_reads_the_record_as_one_after_it_does(
    make_workspace: Prepared, run_cli: RunCli, arguments: tuple[str, ...]
) -> None:
    prepared = make_workspace()

    result = run_cli(prepared, "run-tests", *arguments)

    assert result.exit_code == 0
    assert (block_of(result)["verification"], block_of(result)["tier"]) == ("pass", "full")
    assert result.stderr == ""


@pytest.mark.parametrize("state", ["no-section", "enabled"])
def test_the_arguments_are_read_before_the_unit_is_looked_up(
    make_workspace: Prepared, run_cli: RunCli, state: str
) -> None:
    prepared = make_workspace(section=state == "enabled")

    result = run_cli(prepared, "run-tests", "EX-NO-SUCH-UNIT", "--bogus")

    assert (result.exit_code, result.stdout) == (2, "")
    assert result.stderr == f"ERROR: unknown flag for 'run-tests': '--bogus'; {USAGE}\n"


@pytest.mark.parametrize("state", OFF_SECTIONS)
@pytest.mark.parametrize("flags", VALID_FLAGS)
def test_with_the_feature_off_the_flags_are_accepted_and_the_old_body_runs_as_before(
    make_workspace: Prepared, run_cli: RunCli, state: str, flags: tuple[str, ...]
) -> None:
    prepared = make_workspace(**OFF_WORKSPACES[state])
    checkout = prepared.workspace.checkout
    answers = iter([(0, "", ""), (0, "suite output", "")])

    with mock.patch("devbench.cli.run_command", side_effect=lambda *a, **k: next(answers)) as run_command:
        result = run_cli(prepared, "run-tests", FIRST_UNIT, *flags)

    assert (result.exit_code, result.stdout, result.stderr) == (0, "suite output\n", "")
    assert run_command.call_args_list == [
        mock.call(["make", "-n", "test"], cwd=checkout),
        mock.call(["make", "test"], cwd=checkout, timeout=TEST_TIMEOUT),
    ]
    assert not (prepared.workspace.root / ".devbench").exists()
    assert markers(prepared) == []


@pytest.mark.parametrize("state", OFF_SECTIONS)
def test_with_the_feature_off_the_output_of_a_run_with_flags_is_that_of_the_old_goldens(
    state: str, golden: Callable[[str], str]
) -> None:
    flags = ["--no-cache", "--tier", "fast"]
    section = OFF_SECTIONS[state]

    made = surfaces.render_in_workspace(["run-tests", FIRST_UNIT, *flags], makefile=MAKEFILE, extra_config=section)

    assert made == golden("run-tests-make.txt")


def test_with_the_feature_off_a_suite_without_a_makefile_still_runs_bare_pytest_with_flags(
    golden: Callable[[str], str],
) -> None:
    section = OFF_SECTIONS["disabled-with-tiers"]

    made = surfaces.render_in_workspace(["run-tests", FIRST_UNIT, "--tier", "full"], extra_config=section)

    assert made == golden("run-tests-pytest.txt")


@pytest.mark.parametrize("state", ["no-section", "enabled"])
def test_an_unknown_unit_is_refused_as_before(make_workspace: Prepared, run_cli: RunCli, state: str) -> None:
    prepared = make_workspace(section=state == "enabled")

    result = run_cli(prepared, "run-tests", "EX-NO-SUCH-UNIT")

    assert (result.exit_code, result.stdout) == (1, "")
    assert result.stderr == "ERROR: Work unit 'EX-NO-SUCH-UNIT' not found in backlog\n"


def test_an_enabled_run_prints_the_block_of_run_verification_with_the_tail_of_the_log(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = make_workspace(full=[sh("echo hello from the tier")])

    result = run_cli(prepared, "run-tests", FIRST_UNIT)

    (key_directory,) = prepared.key_directories()
    fields = block_of(result)
    assert result.exit_code == 0
    assert list(fields) == BLOCK_KEYS
    assert (fields["verification"], fields["tier"], fields["cached"]) == ("pass", "full", "false")
    assert fields["key"] == key_directory.name[:12]
    assert fields["log"] == f".devbench/verification-records/{key_directory.name}/0001.log"
    assert tail_of(result) == ["hello from the tier"]
    assert result.stderr == ""


def test_an_enabled_run_defaults_to_the_full_tier_and_takes_the_fast_one_when_asked(
    make_workspace: Prepared, run_cli: RunCli, tmp_path: Path
) -> None:
    fast, full = tmp_path / "fast", tmp_path / "full"
    prepared = make_workspace(fast=[count_to(fast)], full=[count_to(full)])

    by_default = run_cli(prepared, "run-tests", FIRST_UNIT)
    asked_for_fast = run_cli(prepared, "run-tests", FIRST_UNIT, "--tier", "fast")

    assert (block_of(by_default)["tier"], block_of(asked_for_fast)["tier"]) == ("full", "fast")
    assert (executions(full), executions(fast)) == (1, 1)


def test_an_enabled_run_refuses_a_tier_the_repo_does_not_declare(make_workspace: Prepared, run_cli: RunCli) -> None:
    prepared = make_workspace()

    result = run_cli(prepared, "run-tests", FIRST_UNIT, "--tier", "fast")

    assert (result.exit_code, result.stdout) == (1, "")
    assert result.stderr == f"ERROR: verification tier 'fast' is not declared for {REPO}\n"
    assert not (prepared.workspace.root / ".devbench").exists()


def a_real_record_made_to_say(
    prepared: VerificationWorkspace, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch, result: str | None
) -> None:
    """Make the next call of the service answer with the record of a real run saying ``result``; ``None``: no record."""
    run_cli(prepared, "run-tests", FIRST_UNIT)
    (key_directory,) = prepared.key_directories()
    (stored,) = RecordStore(prepared.records).read_all(key_directory.name)
    if result is None:
        outcome = VerificationOutcome(key_directory.name, None, cached=False, waited_seconds=0.0)
    else:
        record = dataclasses.replace(
            stored.record, result=result, abort_reason="timeout" if result == "aborted" else None
        )
        outcome = VerificationOutcome(key_directory.name, dataclasses.replace(stored, record=record), False, 0.0)
    monkeypatch.setattr(cli, "ensure_record", lambda request, store: outcome)


@pytest.mark.parametrize(
    ("result", "exit_code"),
    [("pass", 0), ("fail", 1), ("aborted", 3), (None, 4)],
    ids=["pass", "fail", "aborted", "running"],
)
def test_an_enabled_run_exits_with_the_code_of_the_result(
    make_workspace: Prepared,
    run_cli: RunCli,
    monkeypatch: pytest.MonkeyPatch,
    result: str | None,
    exit_code: int,
) -> None:
    prepared = make_workspace()
    a_real_record_made_to_say(prepared, run_cli, monkeypatch, result)

    called = run_cli(prepared, "run-tests", FIRST_UNIT)

    assert called.exit_code == exit_code
    assert (block_of(called)["verification"], "--- log tail ---" in called.stdout) == (
        ("running", False) if result is None else (result, True)
    )


def test_a_run_still_going_when_the_wait_ends_exits_4_and_leaves_no_marker(
    make_workspace: Prepared, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepared = make_workspace(timeout=1)
    run_cli(prepared, "run-tests", FIRST_UNIT)
    (key_directory,) = prepared.key_directories()
    monkeypatch.setattr(cli, "ensure_record", functools.partial(service.ensure_record, wait_grace_seconds=0))
    marked = len(markers(prepared))

    with acquire_flock(key_directory / "lock", WAIT_SECONDS, 0.02, "held by the test"):
        result = run_cli(prepared, "run-tests", FIRST_UNIT, "--no-cache")

    assert result.exit_code == 4
    assert block_of(result)["verification"] == "running"
    assert len(markers(prepared)) == marked


def test_no_cache_runs_again_and_keeps_both_records(make_workspace: Prepared, run_cli: RunCli, tmp_path: Path) -> None:
    counter = tmp_path / "counter"
    prepared = make_workspace(full=[count_to(counter)])
    first = run_cli(prepared, "run-tests", FIRST_UNIT)
    served = run_cli(prepared, "run-tests", FIRST_UNIT)
    forced = run_cli(prepared, "run-tests", FIRST_UNIT, "--no-cache")

    (key_directory,) = prepared.key_directories()
    assert [block_of(result)["cached"] for result in (first, served, forced)] == ["false", "true", "false"]
    assert executions(counter) == 2
    assert sorted(path.name for path in key_directory.glob("0*.json")) == ["0001.json", "0002.json"]
    assert block_of(forced)["log"].endswith("/0002.log")


@pytest.mark.parametrize("command", ["run-tests", "run-verification"])
@pytest.mark.parametrize("tier", ["fast", "full"])
def test_a_served_fail_says_to_force_a_run_with_the_command_that_was_used(
    make_workspace: Prepared, run_cli: RunCli, tmp_path: Path, command: str, tier: str
) -> None:
    counter = tmp_path / "counter"
    prepared = make_workspace(**{tier: [sh(f"echo run >> {counter}; exit 5")]})
    argv = (command, FIRST_UNIT, "--tier", tier)
    run_cli(prepared, *argv)

    again = run_cli(prepared, *argv)

    assert (again.exit_code, block_of(again)["cached"]) == (1, "true")
    assert block_of(again)["hint"] == f"{command} {FIRST_UNIT} --tier {tier} --no-cache runs it again"
    assert executions(counter) == 1


@pytest.mark.parametrize("command", ["run-tests", "run-verification"])
@pytest.mark.parametrize("tier", ["fast", "full"])
def test_the_refetch_hint_template_takes_the_command_the_unit_and_the_tier(command: str, tier: str) -> None:
    hint = VERIFICATION_REFETCH_HINT_TEMPLATE.format(command=command, unit_id=FIRST_UNIT, tier=tier)

    assert hint == f"{command} {FIRST_UNIT} --tier {tier} --no-cache runs it again"


def test_a_served_pass_prints_no_hint(make_workspace: Prepared, run_cli: RunCli) -> None:
    prepared = make_workspace()
    run_cli(prepared, "run-tests", FIRST_UNIT)

    again = run_cli(prepared, "run-tests", FIRST_UNIT)

    assert (again.exit_code, block_of(again)["cached"]) == (0, "true")
    assert "hint" not in block_of(again)


def test_every_result_that_run_tests_returns_adds_one_marker_to_the_unit(
    make_workspace: Prepared, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepared = make_workspace()
    run_cli(prepared, "run-tests", FIRST_UNIT)
    run_cli(prepared, "run-tests", FIRST_UNIT)
    (key_directory,) = prepared.key_directories()
    (stored,) = RecordStore(prepared.records).read_all(key_directory.name)
    shared = VerificationOutcome(key_directory.name, stored, cached=False, waited_seconds=2.5)
    monkeypatch.setattr(cli, "ensure_record", lambda request, store: shared)
    run_cli(prepared, "run-tests", FIRST_UNIT)

    ran, cached, waited = markers(prepared)

    assert (ran["cached"], cached["cached"], waited["cached"]) == ("false", "true", "false")
    assert float(ran["waited"]) < 1
    assert (cached["waited"], waited["waited"]) == ("0.0", "2.5")
    assert {ran["key"], cached["key"], waited["key"]} == {key_directory.name[:12]}
    assert {ran["tier"], cached["tier"], waited["tier"]} == {"full"}


def test_the_log_tail_is_capped_at_50_lines(make_workspace: Prepared, run_cli: RunCli) -> None:
    prepared = make_workspace(full=[sh("i=1; while [ $i -le 120 ]; do echo line $i; i=$((i+1)); done")])

    result = run_cli(prepared, "run-tests", FIRST_UNIT)

    assert tail_of(result) == [f"line {number}" for number in range(71, 121)]


def test_a_tier_that_prints_nothing_gives_the_block_and_never_no_output(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = make_workspace(full=["true"])

    result = run_cli(prepared, "run-tests", FIRST_UNIT)

    assert list(block_of(result)) == BLOCK_KEYS
    assert "(no output)" not in result.stdout


def test_it_runs_the_declared_commands_and_never_the_make_test_target_of_the_repo(
    make_workspace: Prepared, run_cli: RunCli, tmp_path: Path
) -> None:
    declared, make_test = tmp_path / "declared", tmp_path / "make-test"
    prepared = make_workspace(full=[count_to(declared)])
    (prepared.repo / "Makefile").write_text(f"test:\n\t@echo ran >> {make_test}\n", encoding="utf-8")

    result = run_cli(prepared, "run-tests", FIRST_UNIT)

    assert result.exit_code == 0
    assert (executions(declared), executions(make_test)) == (1, 0)


def test_an_enabled_run_refuses_an_index_with_unmerged_paths_naming_them(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = make_workspace()
    unmerge_a_path(prepared.repo)

    result = run_cli(prepared, "run-tests", FIRST_UNIT)

    assert (result.exit_code, result.stdout) == (1, "")
    assert "has unmerged paths: conflicted.txt" in result.stderr
    assert not (prepared.workspace.root / ".devbench").exists()


def test_a_direct_call_with_the_unit_id_alone_serves_the_block(
    make_workspace: Prepared, run_cli: RunCli, capsys: pytest.CaptureFixture[str]
) -> None:
    prepared = make_workspace()
    run_cli(prepared, "run-tests", FIRST_UNIT)
    capsys.readouterr()

    code = cli.cmd_run_tests(FIRST_UNIT)

    out = capsys.readouterr().out
    assert code == 0
    assert "verification: pass\n" in out
    assert "cached: true\n" in out


@pytest.mark.parametrize(
    "argv",
    [("run-verification", FIRST_UNIT, "--tier", "full"), ("run-tests", FIRST_UNIT)],
    ids=["run-verification", "run-tests"],
)
def test_a_sigterm_while_the_block_is_printed_ends_the_command_and_leaves_one_whole_record(
    make_workspace: Prepared, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch, argv: tuple[str, ...]
) -> None:
    prepared = make_workspace()
    print_the_block = cli._print_verification_block

    def terminate_then_print(*args: Any, **kwargs: Any) -> None:
        os.kill(os.getpid(), signal.SIGTERM)
        print_the_block(*args, **kwargs)

    monkeypatch.setattr(cli, "_print_verification_block", terminate_then_print)
    # A handler that is already in place when the command starts: a command without its own handler lets the signal
    # reach this one and fails the test, instead of ending the test worker.
    reached: list[int] = []
    previous = signal.signal(signal.SIGTERM, lambda signum, frame: reached.append(signum))
    try:
        with pytest.raises(KeyboardInterrupt):
            run_cli(prepared, *argv)
    finally:
        signal.signal(signal.SIGTERM, previous)

    (key_directory,) = prepared.key_directories()
    assert reached == []
    assert [path.name for path in key_directory.glob("0*.json")] == ["0001.json"]
    assert not (key_directory / "running.json").exists()
    with acquire_flock(key_directory / "lock", 0, 0.02, "left held by the command"):
        pass
    assert markers(prepared) == []


def wait_until_gone(pid: int, process_is_running: Callable[[int], bool]) -> bool:
    deadline = time.monotonic() + WAIT_SECONDS
    while process_is_running(pid) and time.monotonic() < deadline:
        time.sleep(0.02)
    return not process_is_running(pid)


def test_sigterm_to_run_tests_records_interrupted_exits_3_and_stops_the_tier(
    make_workspace: Prepared, tmp_path: Path, process_is_running: Callable[[int], bool]
) -> None:
    started, child_pid = tmp_path / "started", tmp_path / "child.pid"
    prepared = make_workspace(full=[sh(f"sleep 20 & echo $! > {child_pid}; touch {started}; wait")])
    process = start_cli(prepared, "run-tests", FIRST_UNIT)
    with running(process):
        wait_until_exists(started)
        process.send_signal(signal.SIGTERM)
        code, output = finish(process)

    (key_directory,) = prepared.key_directories()
    record = json.loads((key_directory / "0001.json").read_text(encoding="utf-8"))
    assert code == 3, output
    assert (record["result"], record["abort_reason"]) == ("aborted", "interrupted")
    assert "abort_reason: interrupted" in output
    assert wait_until_gone(int(child_pid.read_text(encoding="utf-8")), process_is_running)
    assert not (key_directory / "running.json").exists()
