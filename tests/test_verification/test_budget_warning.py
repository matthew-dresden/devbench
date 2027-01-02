"""The warning that ``run-verification`` prints when a unit has waited for suites for too large a share of its time.

The share is ``verification.suite_wait_warning_share``. The wait is that of the records and the markers of the unit on
disk plus the wait of the call itself, and the elapsed time runs from the first time the unit was claimed to now. The
tests freeze the clock of the command, serve a cached answer so that the call does not run anything, and rewrite the
duration of the one record, so that the numbers are exact and a limit can be hit to the second.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Self
from unittest import mock

import pytest
from test_verification import surfaces
from test_verification.conftest import (
    FIRST_UNIT,
    TAIL_HEADER,
    VerificationWorkspace,
    add_a_unit,
    append_marker,
    block_of,
    key_of,
    make_record,
    markers,
)

from devbench import cli
from devbench.constants import VERIFICATION_RECORD_READ_MAX_BYTES, VERIFICATION_WARNING_UNAVAILABLE_LOG
from devbench.verification.service import VerificationOutcome
from devbench.verification.store import RecordStore

FIRST_CLAIM = "2026-01-02 03:04 UTC"
NOW = datetime(2026, 1, 2, 4, 4, tzinfo=UTC)
ELAPSED_SECONDS = 3600.0
WARNING_START = "warning: suite wait for "
Prepared = Callable[..., VerificationWorkspace]
RunCli = Callable[..., surfaces.CliResult]


class FrozenClock(datetime):
    """``datetime`` whose ``now`` is one hour after the first claim of the unit."""

    @classmethod
    def now(cls, tz: Any = None) -> Self:
        return cls.combine(NOW.date(), NOW.timetz())


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "datetime", FrozenClock)


@pytest.fixture(autouse=True)
def keep_the_log_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let ``caplog`` see the log of a command run in this process: ``main`` would replace the root handlers."""
    monkeypatch.setattr(cli, "setup_logging", lambda: None)


def claim_line(stamp: str = FIRST_CLAIM, unit: str = FIRST_UNIT) -> str:
    return f"[{stamp}] [agent/orchestrator] Set {unit} to 'in-progress'\n"


def claim(unit_file: Path, *stamps: str, unit: str = FIRST_UNIT) -> None:
    """Add a claim row to the comments of a unit for each of ``stamps``, in the order given."""
    with unit_file.open("a", encoding="utf-8") as handle:
        for stamp in stamps:
            handle.write("\n" + claim_line(stamp, unit))


def set_the_duration(prepared: VerificationWorkspace, seconds: float) -> None:
    """Make the one record that the workspace holds say that its run took ``seconds``."""
    (key_directory,) = prepared.key_directories()
    path = key_directory / "0001.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["duration_seconds"] = seconds
    path.unlink()  # a record is read-only: write a new file in its place
    path.write_text(json.dumps(document), encoding="utf-8")


WAITED = re.compile(r"waited=\d+(?:\.\d+)?s")


def zero_the_waits(prepared: VerificationWorkspace) -> None:
    """Make every marker of the unit say that its call waited 0.0 seconds: a real call measures its wait."""
    unit_file = prepared.workspace.unit_file
    unit_file.write_text(WAITED.sub("waited=0.0s", unit_file.read_text(encoding="utf-8")), encoding="utf-8")


def primed(
    make_workspace: Prepared,
    run_cli: RunCli,
    *,
    share: float | None,
    wait_seconds: float,
    full: tuple[str, ...] = ("true",),
    stamps: tuple[str, ...] = (FIRST_CLAIM,),
) -> VerificationWorkspace:
    """A workspace whose unit was claimed at ``stamps`` and holds one record of ``wait_seconds``, served next."""
    prepared = make_workspace(full=full, suite_wait_warning_share=share)
    claim(prepared.workspace.unit_file, *stamps)
    run_cli(prepared, "run-verification", FIRST_UNIT, "--tier", "full")
    set_the_duration(prepared, wait_seconds)
    zero_the_waits(prepared)
    return prepared


def serve(run_cli: RunCli, prepared: VerificationWorkspace, command: str = "run-verification") -> surfaces.CliResult:
    arguments = ("--tier", "full") if command == "run-verification" else ()
    return run_cli(prepared, command, FIRST_UNIT, *arguments)


def warnings_of(result: surfaces.CliResult) -> list[str]:
    return [text for text in result.stdout.splitlines() if text.startswith(WARNING_START)]


@pytest.mark.parametrize(
    ("share", "wait_seconds", "warned"),
    [
        (0.5, 1000.0, False),
        (0.5, 1799.9, False),
        (0.5, 1800.0, False),
        (0.5, 1800.5, True),
        (0.5, 2700.0, True),
        (1.0, 3600.0, False),
        (1.0, 3601.0, True),
        (0.01, 36.5, True),
    ],
    ids=[
        "under",
        "just-under",
        "exactly-at-the-limit",
        "just-over",
        "well-over",
        "full-share-at",
        "full-share-over",
        "tiny",
    ],
)
def test_the_warning_appears_only_when_the_wait_is_strictly_more_than_the_share_of_the_elapsed_time(
    make_workspace: Prepared, run_cli: RunCli, share: float, wait_seconds: float, warned: bool
) -> None:
    prepared = primed(make_workspace, run_cli, share=share, wait_seconds=wait_seconds)

    result = serve(run_cli, prepared)

    assert result.exit_code == 0
    assert block_of(result)["cached"] == "true"
    assert len(warnings_of(result)) == int(warned)


def test_the_warning_is_one_line_with_the_numbers_of_the_wait_the_elapsed_time_and_the_limit(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = primed(make_workspace, run_cli, share=0.5, wait_seconds=2700.0)

    result = serve(run_cli, prepared)

    assert warnings_of(result) == [
        f"warning: suite wait for {FIRST_UNIT} is 75.0% of its elapsed time (45.0 of 60.0 minutes); the limit is 50%"
    ]
    assert result.stderr == ""


def test_the_warning_stands_after_the_log_line_and_before_the_log_tail(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = primed(make_workspace, run_cli, share=0.5, wait_seconds=2700.0)

    lines = serve(run_cli, prepared).stdout.splitlines()

    (warning,) = [index for index, text in enumerate(lines) if text.startswith(WARNING_START)]
    assert lines[warning - 1].startswith("log: ")
    assert lines[warning + 1] == TAIL_HEADER


def test_the_warning_stands_after_the_hint_of_a_cached_fail(make_workspace: Prepared, run_cli: RunCli) -> None:
    prepared = primed(make_workspace, run_cli, share=0.5, wait_seconds=2700.0, full=("false",))

    result = serve(run_cli, prepared)

    lines = result.stdout.splitlines()
    (hint,) = [index for index, text in enumerate(lines) if text.startswith("hint: ")]
    (warning,) = [index for index, text in enumerate(lines) if text.startswith(WARNING_START)]
    assert (result.exit_code, hint + 1, warning + 1) == (1, warning, lines.index(TAIL_HEADER))


def test_the_warning_leaves_the_exit_code_the_marker_and_the_other_lines_as_they_are_without_it(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = primed(make_workspace, run_cli, share=0.5, wait_seconds=2700.0, full=("false",))
    marked = len(markers(prepared))

    result = serve(run_cli, prepared)

    lines = result.stdout.splitlines()
    assert result.exit_code == 1
    assert [text.split(": ")[0] for text in lines[: lines.index(TAIL_HEADER)]] == [
        "verification",
        "tier",
        "key",
        "cached",
        "duration_seconds",
        "log",
        "hint",
        "warning",
    ]
    assert len(markers(prepared)) == marked + 1
    assert (markers(prepared)[-1]["cached"], markers(prepared)[-1]["result"]) == ("true", "fail")


@pytest.mark.parametrize("stamps", [(FIRST_CLAIM, "2026-01-02 03:50 UTC"), ("2026-01-02 03:50 UTC", FIRST_CLAIM)])
def test_the_elapsed_time_runs_from_the_first_claim_of_the_unit_whichever_row_comes_first(
    make_workspace: Prepared, run_cli: RunCli, stamps: tuple[str, ...]
) -> None:
    prepared = primed(make_workspace, run_cli, share=0.5, wait_seconds=2700.0, stamps=stamps)

    result = serve(run_cli, prepared)

    assert len(warnings_of(result)) == 1
    assert "(45.0 of 60.0 minutes)" in warnings_of(result)[0]


def test_a_claim_of_another_unit_is_not_the_claim_of_this_one(make_workspace: Prepared, run_cli: RunCli) -> None:
    prepared = make_workspace(suite_wait_warning_share=0.5)
    claim(prepared.workspace.unit_file, "2026-01-02 03:00 UTC", unit="EX-OTHER")
    claim(prepared.workspace.unit_file, FIRST_CLAIM)
    run_cli(prepared, "run-verification", FIRST_UNIT, "--tier", "full")
    set_the_duration(prepared, 2700.0)

    assert "(45.0 of 60.0 minutes)" in warnings_of(serve(run_cli, prepared))[0]


def test_a_claim_row_whose_time_is_not_a_time_is_skipped_and_the_next_claim_is_the_first(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = primed(
        make_workspace, run_cli, share=0.5, wait_seconds=2700.0, stamps=("2026-13-40 99:99 UTC", FIRST_CLAIM)
    )

    assert "(45.0 of 60.0 minutes)" in warnings_of(serve(run_cli, prepared))[0]


def test_a_unit_that_was_never_claimed_gets_no_warning(make_workspace: Prepared, run_cli: RunCli) -> None:
    prepared = primed(make_workspace, run_cli, share=0.5, wait_seconds=2700.0, stamps=())

    result = serve(run_cli, prepared)

    assert (result.exit_code, warnings_of(result)) == (0, [])


def test_a_claim_in_the_future_gives_no_elapsed_time_and_no_warning(make_workspace: Prepared, run_cli: RunCli) -> None:
    later = (NOW + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M UTC")
    prepared = primed(make_workspace, run_cli, share=0.5, wait_seconds=2700.0, stamps=(later,))

    assert warnings_of(serve(run_cli, prepared)) == []


def test_no_share_set_means_no_warning_and_no_read_of_the_unit_or_the_records(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = primed(make_workspace, run_cli, share=None, wait_seconds=2700.0)

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the records or the unit were read")

    with (
        mock.patch("devbench.cli.read_store", refuse),
        mock.patch("devbench.cli.read_unit_markers", refuse),
        mock.patch("devbench.cli.unit_figures", refuse),
    ):
        result = serve(run_cli, prepared)

    assert (result.exit_code, warnings_of(result)) == (0, [])


def test_the_marker_of_the_call_is_not_yet_on_disk_so_the_wait_of_the_call_is_added_once(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = primed(make_workspace, run_cli, share=0.5, wait_seconds=1700.0)
    (key_directory,) = prepared.key_directories()
    (stored,) = RecordStore(prepared.records).read_all(key_directory.name)
    shared = VerificationOutcome(key_directory.name, stored, cached=False, waited_seconds=200.0)

    with mock.patch("devbench.cli.ensure_record", lambda request, store: shared):
        result = serve(run_cli, prepared)

    assert warnings_of(result) == [
        f"warning: suite wait for {FIRST_UNIT} is 52.8% of its elapsed time (31.7 of 60.0 minutes); the limit is 50%"
    ]


@pytest.mark.parametrize(("waited", "warned"), [(799.5, False), (800.0, False), (800.5, True)])
def test_the_wait_of_the_call_alone_can_cross_the_limit(
    make_workspace: Prepared, run_cli: RunCli, waited: float, warned: bool
) -> None:
    prepared = primed(make_workspace, run_cli, share=0.5, wait_seconds=1000.0)
    (key_directory,) = prepared.key_directories()
    (stored,) = RecordStore(prepared.records).read_all(key_directory.name)
    outcome = VerificationOutcome(key_directory.name, stored, cached=False, waited_seconds=waited)

    with mock.patch("devbench.cli.ensure_record", lambda request, store: outcome):
        result = serve(run_cli, prepared)

    assert len(warnings_of(result)) == int(warned)


def test_the_waits_that_markers_record_are_counted_with_the_records(make_workspace: Prepared, run_cli: RunCli) -> None:
    prepared = primed(make_workspace, run_cli, share=0.5, wait_seconds=1000.0)
    (key_directory,) = prepared.key_directories()
    append_marker(prepared.workspace.unit_file, key_directory.name, waited=800.5)

    assert len(warnings_of(serve(run_cli, prepared))) == 1


def test_the_duration_of_a_marker_is_what_it_saved_and_never_a_wait(make_workspace: Prepared, run_cli: RunCli) -> None:
    prepared = primed(make_workspace, run_cli, share=0.5, wait_seconds=1000.0)
    (key_directory,) = prepared.key_directories()
    append_marker(prepared.workspace.unit_file, key_directory.name, duration=900.0, cached=True, waited=0.0)

    assert warnings_of(serve(run_cli, prepared)) == []


def test_the_records_and_markers_of_other_units_and_of_the_commit_check_are_not_counted(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = primed(make_workspace, run_cli, share=0.5, wait_seconds=1000.0)
    other_file = add_a_unit(prepared, "EX-F1-S1-T2")
    store = RecordStore(prepared.records)
    store.write(key_of("b"), 1, make_record(key=key_of("b"), unit_id="EX-F1-S1-T2", duration_seconds=5000.0))
    store.write(key_of("c"), 1, make_record(key=key_of("c"), unit_id="git-ops", duration_seconds=5000.0))
    append_marker(other_file, key_of("b"), waited=5000.0)

    result = serve(run_cli, prepared)

    assert (result.exit_code, warnings_of(result)) == (0, [])


def test_an_aborted_record_of_the_unit_counts_like_any_other_wait(make_workspace: Prepared, run_cli: RunCli) -> None:
    prepared = primed(make_workspace, run_cli, share=0.5, wait_seconds=1000.0)
    store = RecordStore(prepared.records)
    store.write(
        key_of("b"),
        1,
        make_record(key=key_of("b"), result="aborted", tier="fast", duration_seconds=900.0),
    )

    assert len(warnings_of(serve(run_cli, prepared))) == 1


def test_run_tests_over_the_limit_prints_no_warning(make_workspace: Prepared, run_cli: RunCli) -> None:
    prepared = primed(make_workspace, run_cli, share=0.5, wait_seconds=2700.0)

    result = serve(run_cli, prepared, "run-tests")

    assert (result.exit_code, block_of(result)["cached"], warnings_of(result)) == (0, "true", [])


def test_a_call_that_gave_up_waiting_for_a_run_prints_no_warning_and_reads_nothing(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = primed(make_workspace, run_cli, share=0.5, wait_seconds=2700.0)
    (key_directory,) = prepared.key_directories()
    running = VerificationOutcome(key_directory.name, None, cached=False, waited_seconds=3000.0)

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the records or the unit were read")

    with (
        mock.patch("devbench.cli.ensure_record", lambda request, store: running),
        mock.patch("devbench.cli.read_store", refuse),
    ):
        result = serve(run_cli, prepared)

    assert result.exit_code == 4
    assert warnings_of(result) == []


def raise_a_value_error() -> Path:
    raise ValueError("no such file")


@pytest.mark.parametrize("fail", [raise_a_value_error, lambda: Path("no-such-directory") / "unit.md"])
def test_a_unit_file_that_cannot_be_read_gives_no_warning_and_logs_one_line_and_the_marker_is_still_written(
    make_workspace: Prepared,
    run_cli: RunCli,
    caplog: pytest.LogCaptureFixture,
    fail: Callable[[], Path],
) -> None:
    prepared = primed(make_workspace, run_cli, share=0.5, wait_seconds=2700.0)
    real = cli._resolve_work_unit_file
    calls: list[str] = []

    def resolve_for_the_warning_only(unit: Any) -> Path:
        calls.append(unit.id)
        return fail() if len(calls) == 1 else real(unit)

    caplog.set_level(logging.WARNING)
    with mock.patch("devbench.cli._resolve_work_unit_file", resolve_for_the_warning_only):
        result = serve(run_cli, prepared)

    assert (result.exit_code, result.stderr, warnings_of(result)) == (0, "", [])
    assert calls == [FIRST_UNIT, FIRST_UNIT]
    assert [record.getMessage() for record in caplog.records if "suite wait" in record.getMessage()] == [
        VERIFICATION_WARNING_UNAVAILABLE_LOG
    ]


def a_record_text_ending_at(ended_at: str) -> bytes:
    return json.dumps(make_record(key=key_of("b"), ended_at=ended_at).to_document()).encode()


HOSTILE_FILES: dict[str, bytes] = {
    "not-a-record": b"not a record",
    "nested-arrays": b"[" * 100000,
    "nested-arrays-at-the-cap": b"[" * VERIFICATION_RECORD_READ_MAX_BYTES,
    "ended-at-year-1": a_record_text_ending_at("0001-01-01T00:00:00+23:59"),
    "ended-at-year-9999": a_record_text_ending_at("9999-12-31T23:59:59-23:59"),
}
EXCEPTION_WORDS = ("Traceback", "RecursionError", "OverflowError", "recursion", "out of range")


@pytest.mark.parametrize("content", HOSTILE_FILES.values(), ids=HOSTILE_FILES)
def test_a_key_directory_that_cannot_be_read_gives_no_warning_and_logs_one_line(
    make_workspace: Prepared, run_cli: RunCli, caplog: pytest.LogCaptureFixture, content: bytes
) -> None:
    prepared = primed(make_workspace, run_cli, share=0.5, wait_seconds=2700.0)
    broken = prepared.records / key_of("b")
    broken.mkdir()
    (broken / "0001.json").write_bytes(content)
    marked = len(markers(prepared))
    caplog.set_level(logging.WARNING)

    result = serve(run_cli, prepared)

    logged = [record.getMessage() for record in caplog.records]
    assert (result.exit_code, warnings_of(result)) == (0, [])
    assert len(markers(prepared)) == marked + 1
    assert [message for message in logged if "suite wait" in message] == [VERIFICATION_WARNING_UNAVAILABLE_LOG]
    assert not [word for word in EXCEPTION_WORDS if word in result.stdout + result.stderr + "\n".join(logged)]


def test_a_claim_row_out_of_range_in_a_zone_ahead_of_utc_is_skipped_and_the_next_claim_is_the_first(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = primed(
        make_workspace, run_cli, share=0.5, wait_seconds=2700.0, stamps=("0001-01-01 00:00 JST", FIRST_CLAIM)
    )

    with mock.patch("devbench.comment_time.resolve_comment_timezone", lambda: timezone(timedelta(hours=9))):
        result = serve(run_cli, prepared)

    assert "(45.0 of 60.0 minutes)" in warnings_of(result)[0]


@pytest.mark.parametrize("size", [10**306, 17 * 10**307], ids=["two-of-1e306", "two-of-1.7e308"])
def test_a_wait_of_durations_of_any_size_is_a_warning_and_never_an_error(
    make_workspace: Prepared, run_cli: RunCli, size: int
) -> None:
    prepared = primed(make_workspace, run_cli, share=0.5, wait_seconds=size)
    RecordStore(prepared.records).write(key_of("b"), 1, make_record(key=key_of("b"), duration_seconds=size))

    result = serve(run_cli, prepared)

    assert (result.exit_code, len(warnings_of(result))) == (0, 1)
