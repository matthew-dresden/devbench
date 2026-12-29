"""The ``verification`` field of ``read-unit`` and the ``guidance`` of its plain form.

When each appears, what each holds, and that a read only reads.
"""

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
# The three sentences a plain read adds, written out here and not taken from the constants.
GUIDANCE = [
    f"To iterate with fast feedback, run: uv run devbench run-verification {FIRST_UNIT} --tier fast",
    "A fast pass is feedback only: the full tier runs once per code state for review and for the commit, "
    "and the commit is refused without a passing full-tier record for its tree.",
    "Do not run the declared full-tier commands directly: run-tests and run-verification run them once per code "
    "state and share the result. Single test runs that you record in the TDD log are not affected.",
]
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


def test_without_the_flag_the_field_is_there_too_when_enabled_and_is_the_object_the_flag_gives(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = make_workspace()
    run_cli(prepared, "run-tests", FIRST_UNIT)

    plain = read_unit(run_cli, prepared, FIRST_UNIT)
    flagged = read_unit(run_cli, prepared, "--strip-comments", FIRST_UNIT)

    assert list(plain) == [*FIVE_KEYS, "verification"]
    assert plain["verification"] == flagged["verification"]
    assert plain["verification"]["status"] == "pass"
    assert list(plain["verification"]) == FIELD_KEYS


@pytest.mark.parametrize("fast", [None, ["true {selected}"]], ids=["no-fast-tier", "fast-tier"])
def test_the_flag_never_adds_guidance(make_workspace: Prepared, run_cli: RunCli, fast: list[str] | None) -> None:
    prepared = make_workspace(fast=fast)

    document = read_unit(run_cli, prepared, "--strip-comments", FIRST_UNIT)

    assert list(document) == [*FIVE_KEYS, "verification"]


def test_a_plain_read_with_a_fast_tier_declared_ends_with_the_guidance_in_its_three_sentences(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = make_workspace(fast=["true {selected}"], select="list-affected")

    document = read_unit(run_cli, prepared, FIRST_UNIT)

    assert list(document) == [*FIVE_KEYS, "verification", "guidance"]
    assert document["guidance"] == GUIDANCE
    assert document["verification"]["tier"] == "full"


def test_the_guidance_names_the_canonical_unit_id_whatever_the_argument_said(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = make_workspace(fast=["true"])

    document = read_unit(run_cli, prepared, FIRST_UNIT.lower())

    assert document["guidance"] == GUIDANCE
    assert document["guidance"][0].endswith(f"run-verification {FIRST_UNIT} --tier fast")


@pytest.mark.parametrize(
    ("section", "has_guidance"),
    [
        ({"fast": None}, False),
        ({"fast": ["true"]}, True),
        ({"fast": None, "repo_override": {"tiers": {"fast": {"commands": ["true"]}}}}, True),
        ({"fast": ["true"], "repo_override": {"enabled": False}}, None),
    ],
    ids=["full-tier-only", "project-fast-tier", "fast-tier-of-the-repo-only", "repo-switched-off"],
)
def test_the_guidance_is_added_only_when_a_fast_tier_is_declared_for_the_repo_and_verification_is_on_for_it(
    make_workspace: Prepared, run_cli: RunCli, section: dict[str, Any], has_guidance: bool | None
) -> None:
    prepared = make_workspace(**section)

    document = read_unit(run_cli, prepared, FIRST_UNIT)

    if has_guidance is None:
        assert list(document) == FIVE_KEYS
    else:
        assert list(document) == [*FIVE_KEYS, "verification", *(["guidance"] if has_guidance else [])]


def test_a_plain_read_runs_no_command_and_no_selector_and_creates_nothing(
    make_workspace: Prepared, run_cli: RunCli, tmp_path: Path
) -> None:
    counter, selected = tmp_path / "counter", tmp_path / "selector.count"
    prepared = make_workspace(
        full=[count_to(counter)],
        fast=[count_to(counter), "true {selected}"],
        select=sh(f"echo run >> {selected}; echo tests/one"),
        escalate_paths=["src/**"],
    )
    comments = prepared.comments

    read_unit(run_cli, prepared, FIRST_UNIT)
    read_unit(run_cli, prepared, FIRST_UNIT)

    assert (executions(counter), executions(selected)) == (0, 0)
    assert prepared.comments == comments
    assert not (prepared.workspace.root / ".devbench").exists()


def test_a_plain_read_that_cannot_look_up_the_state_keeps_the_fixed_phrase_and_the_guidance(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = make_workspace(fast=["true"])
    unmerge_a_path(prepared.repo)

    document = read_unit(run_cli, prepared, FIRST_UNIT)

    assert list(document) == [*FIVE_KEYS, "verification", "guidance"]
    assert list(document["verification"]) == [*FIELD_KEYS, "error"]
    assert document["verification"]["error"] == "the code state could not be computed"
    assert "conflicted.txt" not in json.dumps(document["verification"])


def test_a_plain_read_with_a_corrupt_record_keeps_the_record_phrase(make_workspace: Prepared, run_cli: RunCli) -> None:
    prepared = make_workspace(fast=["true"])
    run_cli(prepared, "run-tests", FIRST_UNIT)
    (key_directory,) = prepared.key_directories()
    (key_directory / "0002.json").write_text("{not json at all", encoding="utf-8")

    document = read_unit(run_cli, prepared, FIRST_UNIT)

    assert document["verification"]["error"] == "a record of this code state could not be read"
    assert document["guidance"] == GUIDANCE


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


def test_a_fast_pass_of_the_code_state_reads_none_for_the_full_tier_and_the_read_creates_nothing(
    make_workspace: Prepared, run_cli: RunCli, tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    prepared = make_workspace(full=[count_to(counter)], fast=["true"])
    ran = run_cli(prepared, "run-verification", FIRST_UNIT, "--tier", "fast")
    assert block_of(ran)["tier"] == "fast"
    before = sorted(path.name for path in prepared.records.iterdir())

    for argv in (("--strip-comments", FIRST_UNIT), (FIRST_UNIT,)):
        field = read_unit(run_cli, prepared, *argv)["verification"]

        assert (field["tier"], field["status"], field["cached"], field["log"]) == ("full", "none", None, None)
        assert field["key"] != block_of(ran)["key"]
        assert field["request"] == REQUEST_TEXT

    assert executions(counter) == 0
    assert sorted(path.name for path in prepared.records.iterdir()) == before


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
