"""``verification-runs``: one line for every record and every cached answer, oldest first.

The tests run the command in this process over a workspace whose records are written with the store and whose markers
are written with the real marker writer, so a line holds what a person would read. One test starts the real tool as a
process to see the exit code and the output as an operator sees them. A key directory that holds a pipe, a link or text
that is not a record is skipped and counted; the tests that make one run inside ``bounded()``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from test_verification import surfaces
from test_verification.conftest import (
    FIRST_UNIT,
    VerificationWorkspace,
    add_a_unit,
    append_marker,
    bounded,
    key_of,
    make_a_link_to_an_endless_device,
    make_a_pipe,
    make_record,
    snapshot,
)

from devbench import cli
from devbench.constants import VERIFICATION_AUDIT_CLAUSE, VERIFICATION_LISTING_USAGE, VERIFICATION_RECORD_READ_MAX_BYTES
from devbench.verification.store import RecordStore

SECOND_UNIT = "EX-F1-S1-T2"
KEY_A = key_of("a")
KEY_B = key_of("b")
KEY_C = key_of("c")
USAGE_ERROR_START = "ERROR: "
GIT_OPS = "git-ops"
OFF_FOR_THE_REPOSITORY: dict[str, dict[str, object]] = {
    "no-section": {"section": False},
    "disabled-with-tiers": {"enabled": False},
    "disabled-for-the-repo": {"repo_override": {"enabled": False}},
}


def line(
    when: str,
    provenance: str,
    key: str,
    *,
    unit: str = FIRST_UNIT,
    tier: str = "full",
    result: str = "pass",
    sequence: str = "0001",
    duration: str = "1.0",
    abort_reason: str = "-",
    disagreement: str = "false",
    repo: str = surfaces.REPO,
) -> str:
    """One expected line, spelled out field by field so that the order and the names are pinned."""
    return (
        f"{when} {provenance} tier={tier} result={result} key={key[:12]} seq={sequence} duration={duration}s "
        f'abort_reason={abort_reason} disagreement={disagreement} unit="{unit}" repo="{repo}"'
    )


def store_of(prepared: VerificationWorkspace) -> RecordStore:
    return RecordStore(prepared.records)


@pytest.fixture
def two_units(make_workspace: Callable[..., VerificationWorkspace]) -> tuple[VerificationWorkspace, Path, Path]:
    """A workspace with records of two units and of the commit check, and cached answers in both unit files."""
    prepared = make_workspace()
    second_file = add_a_unit(prepared, SECOND_UNIT)
    store = store_of(prepared)
    second: dict[str, Any] = {"key": KEY_B, "unit_id": SECOND_UNIT}
    store.write(KEY_A, 1, make_record(key=KEY_A, ended_at="2026-01-02T03:04:30+00:00"))
    store.write(KEY_B, 1, make_record(**second, ended_at="2026-01-02T03:05:10+00:00"))
    store.write(KEY_B, 2, make_record(**second, sequence=2, result="fail", ended_at="2026-01-02T03:06:00+00:00"))
    store.write(
        KEY_C,
        1,
        make_record(
            key=KEY_C,
            tier="fast",
            result="aborted",
            unit_id=GIT_OPS,
            duration_seconds=2.5,
            ended_at="2026-01-02T03:07:59+00:00",
        ),
    )
    append_marker(second_file, KEY_A, cached=True, stamp="2026-01-02 03:04 UTC")
    append_marker(prepared.workspace.unit_file, KEY_A, cached=True, stamp="2026-01-02 03:09 UTC")
    append_marker(prepared.workspace.unit_file, KEY_B, duration=1.0, cached=False, stamp="2026-01-02 03:08 UTC")
    return prepared, prepared.workspace.unit_file, second_file


ALL_LINES = [
    line("2026-01-02T03:04Z", "ran", KEY_A),
    line("2026-01-02T03:04Z", "cached", KEY_A, unit=SECOND_UNIT, sequence="-", disagreement="-"),
    line("2026-01-02T03:05Z", "ran", KEY_B, unit=SECOND_UNIT),
    line("2026-01-02T03:06Z", "ran", KEY_B, unit=SECOND_UNIT, result="fail", sequence="0002", disagreement="true"),
    line(
        "2026-01-02T03:07Z",
        "aborted",
        KEY_C,
        unit=GIT_OPS,
        tier="fast",
        result="aborted",
        duration="2.5",
        abort_reason="timeout",
    ),
    line("2026-01-02T03:09Z", "cached", KEY_A, sequence="-", disagreement="-"),
]


def test_the_listing_has_a_line_for_every_record_and_cached_answer_oldest_first(
    two_units: tuple[VerificationWorkspace, Path, Path], run_cli: Callable[..., surfaces.CliResult]
) -> None:
    prepared, _, _ = two_units

    result = run_cli(prepared, "verification-runs")

    assert (result.exit_code, result.stderr) == (0, "")
    assert result.stdout.splitlines() == ALL_LINES


def test_the_listing_reads_and_changes_nothing(
    two_units: tuple[VerificationWorkspace, Path, Path],
    run_cli: Callable[..., surfaces.CliResult],
    tmp_path: Path,
) -> None:
    prepared, _, _ = two_units
    before = snapshot(tmp_path)

    run_cli(prepared, "verification-runs")

    assert snapshot(tmp_path) == before


def test_the_listing_of_the_same_store_is_the_same_text_every_time(
    two_units: tuple[VerificationWorkspace, Path, Path], run_cli: Callable[..., surfaces.CliResult]
) -> None:
    prepared, _, _ = two_units

    assert run_cli(prepared, "verification-runs").stdout == run_cli(prepared, "verification-runs").stdout


def test_a_record_comes_before_a_cached_answer_of_the_same_minute(
    two_units: tuple[VerificationWorkspace, Path, Path], run_cli: Callable[..., surfaces.CliResult]
) -> None:
    prepared, _, _ = two_units

    listed = run_cli(prepared, "verification-runs").stdout.splitlines()

    assert listed.index(ALL_LINES[0]) < listed.index(ALL_LINES[1])


def test_only_a_cached_marker_is_a_line_of_its_own(
    two_units: tuple[VerificationWorkspace, Path, Path], run_cli: Callable[..., surfaces.CliResult]
) -> None:
    prepared, _, _ = two_units

    listed = run_cli(prepared, "verification-runs").stdout.splitlines()

    assert len(listed) == 6
    assert not [text for text in listed if "2026-01-02T03:08Z" in text]


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (("--unit", SECOND_UNIT), ALL_LINES[1:4]),
        (("--unit", FIRST_UNIT), [ALL_LINES[0], ALL_LINES[5]]),
        (("--unit", GIT_OPS), [ALL_LINES[4]]),
        (("--unit", "EX-F1-S1-T"), []),
        (("--repo", surfaces.REPO), ALL_LINES),
        (("--repo", surfaces.REPO, "--unit", GIT_OPS), [ALL_LINES[4]]),
        (("--unit", FIRST_UNIT, "--unit", GIT_OPS), [ALL_LINES[4]]),
        (("--unit", GIT_OPS, "--repo", surfaces.REPO, "--unit", FIRST_UNIT), [ALL_LINES[0], ALL_LINES[5]]),
    ],
    ids=[
        "unit-two",
        "unit-one",
        "the-commit-check-label",
        "a-prefix-of-a-unit-is-no-match",
        "repo",
        "repo-and-label",
        "the-last-unit-wins",
        "flags-in-any-order-and-the-last-of-each-wins",
    ],
)
def test_the_flags_keep_the_lines_whose_field_equals_the_value_exactly(
    two_units: tuple[VerificationWorkspace, Path, Path],
    run_cli: Callable[..., surfaces.CliResult],
    arguments: tuple[str, ...],
    expected: list[str],
) -> None:
    prepared, _, _ = two_units

    result = run_cli(prepared, "verification-runs", *arguments)

    assert (result.exit_code, result.stderr) == (0, "")
    assert result.stdout.splitlines() == expected


def test_a_store_without_records_lists_nothing_and_succeeds(
    make_workspace: Callable[..., VerificationWorkspace], run_cli: Callable[..., surfaces.CliResult], tmp_path: Path
) -> None:
    prepared = make_workspace()
    before = snapshot(tmp_path)

    result = run_cli(prepared, "verification-runs")

    assert (result.exit_code, result.stdout, result.stderr) == (0, "", "")
    assert snapshot(tmp_path) == before
    assert not prepared.records.exists()


def test_a_unit_and_a_repository_are_quoted_so_that_a_line_stays_one_line(
    make_workspace: Callable[..., VerificationWorkspace], run_cli: Callable[..., surfaces.CliResult]
) -> None:
    prepared = make_workspace()
    hostile = 'EX"1\nunit=x ' + "\u2028"
    store_of(prepared).write(KEY_A, 1, make_record(key=KEY_A, unit_id=hostile))

    result = run_cli(prepared, "verification-runs")

    (only,) = result.stdout.splitlines()
    assert f"unit={json.dumps(hostile)} repo=" in only
    assert "\n" not in only
    assert run_cli(prepared, "verification-runs", "--unit", hostile).stdout == result.stdout


def test_the_canary_files_and_the_strays_of_the_root_are_not_key_directories_and_are_not_listed(
    two_units: tuple[VerificationWorkspace, Path, Path], run_cli: Callable[..., surfaces.CliResult]
) -> None:
    prepared, _, _ = two_units
    for name in ("canary.json", "canary.lock", "canary.json.tmp"):
        (prepared.records / name).write_text("{}", encoding="utf-8")
    (prepared.records / key_of("e")).write_text("a file named like a key", encoding="utf-8")
    stray = prepared.records / "not-a-key"
    stray.mkdir()
    (stray / "0001.json").write_text(json.dumps(make_record(key=KEY_A).to_document()), encoding="utf-8")

    result = run_cli(prepared, "verification-runs")

    assert (result.exit_code, result.stderr) == (0, "")
    assert result.stdout.splitlines() == ALL_LINES


def test_a_marker_that_names_no_record_is_not_listed(
    two_units: tuple[VerificationWorkspace, Path, Path], run_cli: Callable[..., surfaces.CliResult]
) -> None:
    prepared, first_file, _ = two_units
    append_marker(first_file, key_of("d"), cached=True, stamp="2026-01-02 03:10 UTC")

    assert run_cli(prepared, "verification-runs").stdout.splitlines() == ALL_LINES


def resolved_for_the_first_unit_only(unresolvable: Callable[[], Path]) -> Callable[[Any], Path]:
    """A replacement for the file resolver: the real file for the first unit, what ``unresolvable`` makes otherwise."""
    real = cli._resolve_work_unit_file

    def resolve(unit: Any) -> Path:
        return real(unit) if unit.id == FIRST_UNIT else unresolvable()

    return resolve


def raise_a_value_error() -> Path:
    raise ValueError("no such file")


@pytest.mark.parametrize("make_path", [raise_a_value_error, lambda: Path("no-such-directory") / "unit.md"])
def test_a_unit_file_that_cannot_be_read_loses_its_cached_answers_and_stops_nothing_else(
    two_units: tuple[VerificationWorkspace, Path, Path],
    run_cli: Callable[..., surfaces.CliResult],
    make_path: Callable[[], Path],
) -> None:
    prepared, _, _ = two_units

    with mock.patch("devbench.cli._resolve_work_unit_file", resolved_for_the_first_unit_only(make_path)):
        result = run_cli(prepared, "verification-runs")

    assert (result.exit_code, result.stderr) == (0, "")
    assert result.stdout.splitlines() == [text for index, text in enumerate(ALL_LINES) if index != 1]


def write_text_that_is_not_a_record(path: Path) -> None:
    path.write_text("not a record", encoding="utf-8")


def write_these_bytes(content: bytes) -> Callable[[Path], None]:
    def write(path: Path) -> None:
        path.write_bytes(content)

    return write


def write_a_complete_record_with(**changes: Any) -> Callable[[Path], None]:
    """A record of the key that names its directory, whole but for the fields ``changes`` replace."""

    def write(path: Path) -> None:
        path.write_text(json.dumps(make_record(key=path.parent.name, **changes).to_document()), encoding="utf-8")

    return write


HOSTILE_KEY_DIRECTORIES: dict[str, Callable[[Path], None]] = {
    "text-that-is-not-a-record": write_text_that_is_not_a_record,
    "a-pipe": make_a_pipe,
    "a-link-to-an-endless-device": make_a_link_to_an_endless_device,
    "nested-arrays": write_these_bytes(b"[" * 100000),
    "nested-arrays-at-the-cap": write_these_bytes(b"[" * VERIFICATION_RECORD_READ_MAX_BYTES),
    "nested-objects": write_these_bytes(b'{"a":' * 100000),
    "ended-at-year-1": write_a_complete_record_with(ended_at="0001-01-01T00:00:00+23:59"),
    "ended-at-year-9999": write_a_complete_record_with(ended_at="9999-12-31T23:59:59-23:59"),
    "a-duration-of-nan": write_a_complete_record_with(duration_seconds=float("nan")),
}
EXCEPTION_WORDS = ("Traceback", "RecursionError", "OverflowError", "recursion", "out of range")


@pytest.mark.parametrize("name", HOSTILE_KEY_DIRECTORIES)
def test_a_key_directory_that_cannot_be_read_is_skipped_and_counted_on_standard_error(
    two_units: tuple[VerificationWorkspace, Path, Path], run_cli: Callable[..., surfaces.CliResult], name: str
) -> None:
    prepared, _, _ = two_units
    directory = prepared.records / key_of("d")
    directory.mkdir()
    HOSTILE_KEY_DIRECTORIES[name](directory / "0001.json")

    with bounded():
        result = run_cli(prepared, "verification-runs")

    assert result.exit_code == 0
    assert result.stdout.splitlines() == ALL_LINES
    assert result.stderr == "warning: 1 key directories could not be read\n"
    assert not [word for word in EXCEPTION_WORDS if word in result.stdout + result.stderr]


def test_the_warning_counts_one_key_directory_once_however_many_of_its_files_are_hostile(
    two_units: tuple[VerificationWorkspace, Path, Path], run_cli: Callable[..., surfaces.CliResult]
) -> None:
    prepared, _, _ = two_units
    directory = prepared.records / key_of("d")
    directory.mkdir()
    make_a_pipe(directory / "0001.json")
    (directory / "0002.json").write_text("not a record", encoding="utf-8")

    with bounded():
        result = run_cli(prepared, "verification-runs")

    assert result.stdout.splitlines() == ALL_LINES
    assert result.stderr == "warning: 1 key directories could not be read\n"


@pytest.mark.parametrize("arguments", [("--repo",), ("--unit",), ("--unit", FIRST_UNIT, "--repo")])
def test_a_flag_without_a_value_is_a_usage_error(
    two_units: tuple[VerificationWorkspace, Path, Path],
    run_cli: Callable[..., surfaces.CliResult],
    arguments: tuple[str, ...],
) -> None:
    prepared, _, _ = two_units

    result = run_cli(prepared, "verification-runs", *arguments)

    assert (result.exit_code, result.stdout) == (2, "")
    assert result.stderr == f"ERROR: {arguments[-1]} requires a value; {VERIFICATION_LISTING_USAGE}\n"


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (("--tier", "full"), "unknown flag for 'verification-runs': '--tier'"),
        (("-x",), "unknown flag for 'verification-runs': '-x'"),
        ((FIRST_UNIT,), f"verification-runs takes no positional argument, got '{FIRST_UNIT}'"),
        (("--unit", FIRST_UNIT, "extra"), "verification-runs takes no positional argument, got 'extra'"),
    ],
    ids=["an-unknown-flag", "a-short-flag", "a-positional", "a-positional-after-a-flag"],
)
def test_a_wrong_argument_is_a_usage_error_with_the_usage_line_and_no_output(
    two_units: tuple[VerificationWorkspace, Path, Path],
    run_cli: Callable[..., surfaces.CliResult],
    arguments: tuple[str, ...],
    message: str,
) -> None:
    prepared, _, _ = two_units

    result = run_cli(prepared, "verification-runs", *arguments)

    assert (result.exit_code, result.stdout) == (2, "")
    assert result.stderr == f"ERROR: {message}; {VERIFICATION_LISTING_USAGE}\n"


@pytest.mark.parametrize("configured", OFF_FOR_THE_REPOSITORY)
def test_with_verification_off_for_every_repository_the_listing_says_so_and_exits_1(
    make_workspace: Callable[..., VerificationWorkspace], run_cli: Callable[..., surfaces.CliResult], configured: str
) -> None:
    prepared = make_workspace(**OFF_FOR_THE_REPOSITORY[configured])

    result = run_cli(prepared, "verification-runs")

    assert (result.exit_code, result.stdout) == (1, "")
    assert result.stderr == "ERROR: verification is not enabled for any repository\n"


def test_a_wrong_argument_is_a_usage_error_also_when_verification_is_off(
    make_workspace: Callable[..., VerificationWorkspace], run_cli: Callable[..., surfaces.CliResult]
) -> None:
    prepared = make_workspace(section=False)

    result = run_cli(prepared, "verification-runs", "--bad")

    assert (result.exit_code, result.stdout) == (2, "")
    assert result.stderr.startswith(USAGE_ERROR_START)


def test_a_repository_that_is_not_enabled_is_named_and_exits_1(
    two_units: tuple[VerificationWorkspace, Path, Path], run_cli: Callable[..., surfaces.CliResult]
) -> None:
    prepared, _, _ = two_units

    result = run_cli(prepared, "verification-runs", "--repo", "other/repo")

    assert (result.exit_code, result.stdout) == (1, "")
    assert result.stderr == "ERROR: verification is not enabled for other/repo\n"


def test_an_index_that_cannot_be_read_is_reported_by_the_shared_handler_under_the_command_name(
    two_units: tuple[VerificationWorkspace, Path, Path], run_cli: Callable[..., surfaces.CliResult]
) -> None:
    prepared, _, _ = two_units
    (prepared.workspace.root / "BACKLOG.md").unlink()

    with (
        mock.patch("devbench.cli.exit_with_index_error", side_effect=SystemExit(1)) as handler,
        pytest.raises(SystemExit) as raised,
    ):
        run_cli(prepared, "verification-runs")

    assert raised.value.code == 1
    (call,) = handler.call_args_list
    assert call.args[0] == "verification-runs"
    assert call.args[1] == prepared.workspace.root / "BACKLOG.md"
    assert isinstance(call.args[2], FileNotFoundError)


def test_the_command_is_registered_with_no_required_argument_and_flags_that_are_not_positionals() -> None:
    function, minimum, description = cli._COMMANDS["verification-runs"]

    assert function is cli.cmd_verification_runs
    assert minimum == 0
    assert "verification-runs" in cli._VARIADIC_COMMANDS
    assert description.splitlines()[0].endswith(VERIFICATION_LISTING_USAGE.removeprefix("usage: "))
    assert description.endswith(VERIFICATION_AUDIT_CLAUSE)
    assert "--repo" in description and "--unit" in description


def test_the_real_tool_lists_the_runs_and_exits_0(two_units: tuple[VerificationWorkspace, Path, Path]) -> None:
    prepared, _, _ = two_units

    result = prepared.workspace.run("verification-runs", "--unit", SECOND_UNIT)

    assert (result.exit_code, result.stderr) == (0, "")
    assert result.stdout.splitlines() == ALL_LINES[1:4]
