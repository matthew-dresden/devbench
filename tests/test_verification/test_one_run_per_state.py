"""One run per code state, however many judges read it, and a fresh run when a judge asks for one.

The proofs count how many times a declared command ran. A thread test calls the function that ``run-tests`` and
``run-verification`` share, and a process test starts real ``devbench`` processes. Every wait is on a file that the
thing waited for creates, before the step that depends on it, and is bounded by ``WAIT_SECONDS``: a waiter whose file
never appears fails; it cannot hang.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from test_verification import surfaces
from test_verification.conftest import (
    FIRST_UNIT,
    Arrivals,
    VerificationWorkspace,
    block_of,
    count_to,
    executions,
    finish,
    markers,
    run_in_threads,
    running,
    sh,
    snapshot,
    start_cli,
    wait_for,
    wait_until_exists,
)
from test_verification.surfaces import CliResult

from devbench import cli
from devbench.verification import service
from devbench.verification.store import RecordStore

Prepared = Callable[..., VerificationWorkspace]
JUDGES = 8
MEASURABLE_SECONDS = 0.3
RUN_TESTS = ("run-tests", FIRST_UNIT)
READ_UNIT = ("read-unit", "--strip-comments", FIRST_UNIT)


def field_of(result: CliResult) -> dict[str, Any]:
    """The ``verification`` object that a ``read-unit --strip-comments`` process printed."""
    assert (result.exit_code, result.stderr) == (0, ""), result
    field: dict[str, Any] = json.loads(result.stdout)["verification"]
    return field


def test_eight_judges_on_one_state_run_the_command_once_and_each_leaves_a_marker(
    make_workspace: Prepared,
    bind_cli: Callable[[VerificationWorkspace], None],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counter, release = tmp_path / "counter", tmp_path / "release"
    prepared = make_workspace(full=[sh(f"echo run >> {counter}; {wait_for(release)} && sleep 0.4")])
    bind_cli(prepared)
    args = cli._RunVerificationArgs(unit_id=FIRST_UNIT, tier="full", no_cache=False)
    prepared_request = cli._prepare_verification(args)
    assert prepared_request is not None
    unit, request = prepared_request
    # The first caller holds the lock until the eighth has reached it, so that all eight really overlap.
    monkeypatch.setattr(service, "acquire_flock", Arrivals(JUDGES, release).wrap(service.acquire_flock))

    codes = run_in_threads(JUDGES, lambda: cli._serve_verification(unit, request, args, "run-tests"))

    (key_directory,) = prepared.key_directories()
    assert codes == [0] * JUDGES
    assert executions(counter) == 1
    assert sorted(path.name for path in key_directory.glob("0*.json")) == ["0001.json"]
    found = markers(prepared)
    assert len(found) == JUDGES
    assert {marker["cached"] for marker in found} == {"false"}
    assert {marker["result"] for marker in found} == {"pass"}
    assert sum(float(marker["waited"]) < MEASURABLE_SECONDS for marker in found) == 1
    assert sum(float(marker["waited"]) >= MEASURABLE_SECONDS for marker in found) == JUDGES - 1
    (stored,) = RecordStore(prepared.records).read_all(key_directory.name)
    assert stored.record.result == "pass"


def test_judges_in_separate_processes_share_one_run_and_a_reader_neither_waits_nor_starts_one(
    make_workspace: Prepared, tmp_path: Path
) -> None:
    counter, started, release, arrived = (tmp_path / name for name in ("counter", "started", "release", "arrived"))
    prepared = make_workspace(full=[sh(f"echo run >> {counter}; touch {started}; {wait_for(release)}")])
    workspace = prepared.workspace
    first = start_cli(prepared, *RUN_TESTS)
    with running(first):
        wait_until_exists(started)
        second = start_cli(prepared, *RUN_TESTS, arrived=arrived)
        with running(second):
            wait_until_exists(arrived)

            reader = field_of(workspace.run(*READ_UNIT))

            assert (reader["status"], reader["cached"], reader["duration_seconds"], reader["log"]) == (
                "running",
                False,
                None,
                None,
            )
            assert executions(counter) == 1
            release.touch()
            first_code, first_output = finish(first)
            second_code, second_output = finish(second)

    assert (first_code, second_code) == (0, 0), first_output + second_output
    assert executions(counter) == 1
    (key_directory,) = prepared.key_directories()
    assert reader["key"] == key_directory.name[:12]
    assert sorted(path.name for path in key_directory.glob("0*.json")) == ["0001.json"]
    assert len(markers(prepared)) == 2

    after = field_of(workspace.run(*READ_UNIT))
    served = workspace.run(*RUN_TESTS)

    assert (after["status"], after["cached"], after["key"]) == ("pass", True, key_directory.name[:12])
    assert (served.exit_code, "cached: true" in served.stdout) == (0, True)
    assert executions(counter) == 1
    assert len(markers(prepared)) == 3

    (prepared.repo / "README.md").write_text("# Edited\n", encoding="utf-8")
    edited = field_of(workspace.run(*READ_UNIT))
    ran_again = workspace.run(*RUN_TESTS)

    assert (edited["status"], edited["cached"], edited["log"]) == ("none", None, None)
    assert edited["key"] != reader["key"]
    assert (ran_again.exit_code, "cached: false" in ran_again.stdout) == (0, True)
    assert executions(counter) == 2
    assert len(prepared.key_directories()) == 2


def test_a_judge_can_force_a_fresh_run_and_one_arriving_during_a_run_shares_it(
    make_workspace: Prepared, tmp_path: Path
) -> None:
    counter, started, release, arrived = (tmp_path / name for name in ("counter", "started", "release", "arrived"))
    prepared = make_workspace(full=[sh(f"echo run >> {counter}; touch {started}; {wait_for(release)}")])
    workspace = prepared.workspace
    release.touch()
    forced = ("run-tests", FIRST_UNIT, "--no-cache")

    first = workspace.run(*RUN_TESTS)
    served = workspace.run(*RUN_TESTS)
    again = workspace.run(*forced)

    (key_directory,) = prepared.key_directories()
    assert [(result.exit_code, "cached: true" in result.stdout) for result in (first, served, again)] == [
        (0, False),
        (0, True),
        (0, False),
    ]
    assert executions(counter) == 2
    assert sorted(path.name for path in key_directory.glob("0*.json")) == ["0001.json", "0002.json"]
    assert field_of(workspace.run(*READ_UNIT))["status"] == "pass"

    release.unlink()
    started.unlink()
    runner = start_cli(prepared, *forced)
    with running(runner):
        wait_until_exists(started)
        joiner = start_cli(prepared, *forced, arrived=arrived)
        with running(joiner):
            wait_until_exists(arrived)
            release.touch()
            runner_code, runner_output = finish(runner)
            joiner_code, joiner_output = finish(joiner)

    assert (runner_code, joiner_code) == (0, 0), runner_output + joiner_output
    assert executions(counter) == 3
    assert sorted(path.name for path in key_directory.glob("0*.json")) == ["0001.json", "0002.json", "0003.json"]


def test_turning_it_off_runs_nothing_and_writes_nothing_and_turning_it_on_again_serves_the_record(
    make_workspace: Prepared, run_cli: Callable[..., CliResult], tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    prepared = make_workspace(full=[count_to(counter)])
    config = prepared.workspace.config_file
    on = config.read_text(encoding="utf-8")
    call = ("run-verification", FIRST_UNIT, "--tier", "full")

    first = run_cli(prepared, *call)

    assert (first.exit_code, executions(counter)) == (0, 1)
    records, comments = snapshot(prepared.records), prepared.comments

    config.write_text(on.replace('"enabled": true', '"enabled": false'), encoding="utf-8")
    off = run_cli(prepared, *call)

    assert (off.exit_code, off.stdout) == (1, "")
    assert off.stderr == f"ERROR: verification is not enabled for {surfaces.REPO}\n"
    assert executions(counter) == 1
    assert snapshot(prepared.records) == records
    assert prepared.comments == comments

    config.write_text(on, encoding="utf-8")
    again = run_cli(prepared, *call)

    assert again.exit_code == 0
    assert block_of(again)["cached"] == "true"
    assert executions(counter) == 1
