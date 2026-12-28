"""The ``verification`` field of ``read-unit --strip-comments``: when it appears, what it holds, that it only reads."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from test_verification.conftest import (
    FIRST_UNIT,
    WAIT_SECONDS,
    VerificationWorkspace,
    block_of,
    bounded,
    count_to,
    executions,
    sh,
    unmerge_a_path,
    verification_section,
)
from test_verification.surfaces import CliResult, build_workspace

from devbench.utils.locking import acquire_flock

Prepared = Callable[..., VerificationWorkspace]
RunCli = Callable[..., CliResult]
FIVE_KEYS = ["unit_id", "work_unit_path", "repo_path", "repo", "content"]
FIELD_KEYS = ["tier", "status", "key", "cached", "duration_seconds", "log", "request"]
REQUEST_TEXT = f"uv run devbench run-tests {FIRST_UNIT}"
OFF_WORKSPACES: dict[str, dict[str, Any]] = {
    "no-section": {"section": False},
    "disabled-with-tiers": {"enabled": False, "fast": ["true"]},
    "disabled-for-the-repo": {"fast": ["true"], "repo_override": {"enabled": False}},
}


def read_unit(run_cli: RunCli, prepared: VerificationWorkspace, *args: str) -> dict[str, Any]:
    """Run ``read-unit <args>``, which must exit 0 and say nothing on standard error, and parse what it prints."""
    result = run_cli(prepared, "read-unit", *args)
    assert (result.exit_code, result.stderr) == (0, "")
    document: dict[str, Any] = json.loads(result.stdout)
    return document


def verification_of(run_cli: RunCli, prepared: VerificationWorkspace) -> dict[str, Any]:
    document = read_unit(run_cli, prepared, "--strip-comments", FIRST_UNIT)
    assert list(document) == [*FIVE_KEYS, "verification"]
    field: dict[str, Any] = document["verification"]
    return field


@pytest.mark.parametrize("state", OFF_WORKSPACES)
def test_with_the_feature_off_the_flag_adds_no_field(make_workspace: Prepared, run_cli: RunCli, state: str) -> None:
    prepared = make_workspace(**OFF_WORKSPACES[state])

    document = read_unit(run_cli, prepared, "--strip-comments", FIRST_UNIT)

    assert list(document) == FIVE_KEYS
    assert not (prepared.workspace.root / ".devbench").exists()


def test_without_the_flag_there_is_no_field_even_when_enabled(make_workspace: Prepared, run_cli: RunCli) -> None:
    prepared = make_workspace()
    run_cli(prepared, "run-tests", FIRST_UNIT)

    document = read_unit(run_cli, prepared, FIRST_UNIT)

    assert list(document) == FIVE_KEYS


def test_with_the_flag_the_five_keys_keep_their_order_and_the_field_comes_last(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = make_workspace()

    flagged = read_unit(run_cli, prepared, "--strip-comments", FIRST_UNIT)
    plain = read_unit(run_cli, prepared, FIRST_UNIT)

    assert list(flagged) == [*FIVE_KEYS, "verification"]
    assert list(flagged["verification"]) == FIELD_KEYS
    assert {name: flagged[name] for name in FIVE_KEYS if name != "content"} == {
        name: plain[name] for name in FIVE_KEYS if name != "content"
    }
    assert "## Comments" not in flagged["content"]
    assert "## Comments" in plain["content"]


def test_a_code_state_nobody_has_verified_reads_none_and_the_read_creates_nothing(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = make_workspace()

    field = verification_of(run_cli, prepared)

    assert field == {
        "tier": "full",
        "status": "none",
        "key": field["key"],
        "cached": None,
        "duration_seconds": None,
        "log": None,
        "request": REQUEST_TEXT,
    }
    assert len(field["key"]) == 12
    assert not (prepared.workspace.root / ".devbench").exists()


def test_a_pass_reads_pass_with_the_key_and_the_log_that_run_tests_printed(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = make_workspace()
    ran = run_cli(prepared, "run-tests", FIRST_UNIT)

    field = verification_of(run_cli, prepared)

    block = block_of(ran)
    assert (field["status"], field["cached"], field["tier"]) == ("pass", True, "full")
    assert field["key"] == block["key"]
    assert field["log"] == block["log"]
    assert field["duration_seconds"] == float(block["duration_seconds"])
    assert field["request"] == REQUEST_TEXT


def test_a_fail_reads_fail_and_stays_fail_when_read_again(make_workspace: Prepared, run_cli: RunCli) -> None:
    prepared = make_workspace(full=[sh("exit 3")])
    ran = run_cli(prepared, "run-tests", FIRST_UNIT)

    first = verification_of(run_cli, prepared)
    second = verification_of(run_cli, prepared)

    assert ran.exit_code == 1
    assert first == second
    assert (first["status"], first["cached"], first["log"]) == ("fail", True, block_of(ran)["log"])


def test_an_abort_then_a_run_in_flight_read_aborted_and_then_running(make_workspace: Prepared, run_cli: RunCli) -> None:
    prepared = make_workspace(full=["sleep 20"], timeout=1)
    ran = run_cli(prepared, "run-tests", FIRST_UNIT)
    (key_directory,) = prepared.key_directories()

    aborted = verification_of(run_cli, prepared)
    with acquire_flock(key_directory / "lock", WAIT_SECONDS, 0.02, "held by the test"), bounded():
        running = verification_of(run_cli, prepared)

    assert ran.exit_code == 3
    assert (aborted["status"], aborted["cached"], aborted["log"]) == ("aborted", False, block_of(ran)["log"])
    assert (running["status"], running["cached"], running["duration_seconds"], running["log"]) == (
        "running",
        False,
        None,
        None,
    )
    assert running["key"] == aborted["key"] == key_directory.name[:12]


def test_an_edit_to_the_code_reads_none_again_and_the_old_record_stays(
    make_workspace: Prepared, run_cli: RunCli, tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    prepared = make_workspace(full=[count_to(counter)])
    run_cli(prepared, "run-tests", FIRST_UNIT)
    before = verification_of(run_cli, prepared)
    (prepared.repo / "README.md").write_text("# Edited\n", encoding="utf-8")

    after = verification_of(run_cli, prepared)

    assert before["status"] == "pass"
    assert (after["status"], after["cached"], after["log"]) == ("none", None, None)
    assert after["key"] != before["key"]
    assert executions(counter) == 1


def test_the_request_is_built_from_the_canonical_unit_id_and_not_from_the_argument(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = make_workspace()

    document = read_unit(run_cli, prepared, "--strip-comments", FIRST_UNIT.lower())

    assert document["unit_id"] == FIRST_UNIT
    assert document["verification"]["request"] == REQUEST_TEXT


def test_a_read_runs_no_declared_command_and_writes_no_marker(
    make_workspace: Prepared, run_cli: RunCli, tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    prepared = make_workspace(full=[count_to(counter)])
    comments = prepared.comments

    verification_of(run_cli, prepared)
    verification_of(run_cli, prepared)

    assert executions(counter) == 0
    assert prepared.comments == comments
    assert not (prepared.workspace.root / ".devbench").exists()


def test_an_index_with_unmerged_paths_gives_none_and_the_code_state_phrase(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = make_workspace()
    unmerge_a_path(prepared.repo)

    field = verification_of(run_cli, prepared)

    assert list(field) == [*FIELD_KEYS, "error"]
    assert (field["status"], field["key"], field["cached"], field["log"]) == ("none", None, None, None)
    assert field["error"] == "the code state could not be computed"
    assert "conflicted.txt" not in json.dumps(field)


def test_a_checkout_that_is_not_a_repository_gives_none_and_the_code_state_phrase(
    tmp_path: Path, run_cli: RunCli
) -> None:
    section = verification_section(enabled=True, full=["true"], fast=None, timeout=30)
    workspace = build_workspace(tmp_path / "workspace", extra_config=section)
    prepared = VerificationWorkspace(workspace=workspace, repo=workspace.checkout)

    field = verification_of(run_cli, prepared)

    assert (field["status"], field["key"], field["error"]) == ("none", None, "the code state could not be computed")
    assert field["request"] == REQUEST_TEXT


def test_a_corrupt_record_gives_none_and_the_record_phrase_without_quoting_the_file(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = make_workspace()
    run_cli(prepared, "run-tests", FIRST_UNIT)
    (key_directory,) = prepared.key_directories()
    (key_directory / "0002.json").write_text("{not json at all", encoding="utf-8")

    field = verification_of(run_cli, prepared)

    assert (field["status"], field["key"], field["cached"], field["log"]) == (
        "none",
        key_directory.name[:12],
        None,
        None,
    )
    assert field["error"] == "a record of this code state could not be read"
    assert "0002.json" not in json.dumps(field)
    assert "not json" not in json.dumps(field)


def test_the_field_is_built_for_every_flagged_read_and_leaves_the_other_keys_alone(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = make_workspace()

    first = read_unit(run_cli, prepared, "--strip-comments", FIRST_UNIT)
    second = read_unit(run_cli, prepared, "--strip-comments", FIRST_UNIT)

    assert first == second
