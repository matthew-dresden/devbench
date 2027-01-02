"""The canary: every Nth code state that the commit check looks at, one that already has a passing record is run again.

``TestTakeTurn`` drives the counter and its decision as a table, with the file read back after each row and every
hostile file inside ``bounded()``. ``TestThroughTheCheck`` drives ``require_verified_tree`` on real git repositories
with the real service and the commands ``true``, ``false``, a script that counts its runs and a test of a flag file
that lives outside the checkout, so a flip from pass to fail changes no key.

Every wait is bounded by an event, none sleeps: the lock tests make one attempt (a bound of 0), the thread test waits on
a barrier and on ``Future.result`` with a timeout, and a hostile file is opened without blocking.
"""

from __future__ import annotations

import dataclasses
import functools
import inspect
import itertools
import json
import logging
import stat
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar
from unittest import mock

import pytest
from test_verification import surfaces
from test_verification.conftest import (
    OFF_CONFIGURATIONS,
    CommitCheck,
    bounded,
    count_to,
    executions,
    key_of,
    make_a_directory,
    make_a_link_to_an_endless_device,
    make_a_pipe,
    make_record,
    run_in_threads,
    sh,
    stage,
)

from devbench import constants
from devbench.utils.locking import acquire_flock
from devbench.verification import stats
from devbench.verification.canary import Turn, take_turn
from devbench.verification.commit_check import VerificationRefusal
from devbench.verification.request import VerificationRequest
from devbench.verification.service import VerificationOutcome, ensure_record, keyed_state
from devbench.verification.store import RecordStore, StoredRecord

STATE_FILE = "canary.json"
LOCK_FILE = "canary.lock"
TEMPORARY_FILE = "canary.json.tmp"
KEY_A = key_of("a")
KEY_B = key_of("b")
COMMIT_LOGGER = "devbench.verification.commit_check"
NOW = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)


def write_state(root: Path, count: int, last_key: str | None) -> bytes:
    root.mkdir(parents=True, exist_ok=True)
    document = {"version": 1, "units_since_canary": count, "last_key": last_key}
    (root / STATE_FILE).write_text(json.dumps(document), encoding="utf-8")
    return (root / STATE_FILE).read_bytes()


def read_state(root: Path) -> dict[str, object]:
    document: dict[str, object] = json.loads((root / STATE_FILE).read_text(encoding="utf-8"))
    return document


def make_a_link_to_the_state(path: Path) -> None:
    target = path.parent / "target.json"
    target.write_text("{}", encoding="utf-8")
    path.symlink_to(target)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "records"


class TestTakeTurn:
    @pytest.mark.parametrize(
        ("case", "every", "state", "key", "prior", "turn", "written"),
        [
            ("a-retried-key-changes-nothing", 1, (5, KEY_A), KEY_A, True, Turn.ORDINARY, None),
            ("a-retried-key-with-no-pass-changes-nothing", 1, (5, KEY_A), KEY_A, False, Turn.ORDINARY, None),
            ("below-the-bound", 3, (0, KEY_A), KEY_B, True, Turn.ORDINARY, (1, KEY_B)),
            ("one-below-the-bound-after-two", 3, (1, KEY_A), KEY_B, True, Turn.ORDINARY, (2, KEY_B)),
            ("at-the-bound-with-a-pass", 3, (2, KEY_A), KEY_B, True, Turn.FORCE, (0, KEY_B)),
            ("over-the-bound-with-a-pass", 3, (7, KEY_A), KEY_B, True, Turn.FORCE, (0, KEY_B)),
            ("at-the-bound-with-no-pass", 3, (2, KEY_A), KEY_B, False, Turn.ORDINARY, (3, KEY_B)),
            ("over-the-bound-with-no-pass", 3, (7, KEY_A), KEY_B, False, Turn.ORDINARY, (8, KEY_B)),
            ("every-unit-forces-every-new-key", 1, (0, KEY_A), KEY_B, True, Turn.FORCE, (0, KEY_B)),
            ("every-unit-with-no-pass", 1, (0, KEY_A), KEY_B, False, Turn.ORDINARY, (1, KEY_B)),
        ],
    )
    def test_the_table(
        self,
        root: Path,
        case: str,
        every: int,
        state: tuple[int, str],
        key: str,
        prior: bool,
        turn: Turn,
        written: tuple[int, str] | None,
    ) -> None:
        before = write_state(root, *state)

        with bounded():
            decided = take_turn(root, every, key, has_prior_pass=prior)

        assert decided is turn
        if written is None:
            assert (root / STATE_FILE).read_bytes() == before
        else:
            assert read_state(root) == {"version": 1, "units_since_canary": written[0], "last_key": written[1]}
        assert not (root / TEMPORARY_FILE).exists()

    @pytest.mark.parametrize(
        ("every", "prior", "turn", "count"),
        [(1, True, Turn.FORCE, 0), (2, True, Turn.ORDINARY, 1), (2, False, Turn.ORDINARY, 1)],
        ids=["every-unit", "every-second-unit-the-first-look", "no-pass-the-first-look"],
    )
    def test_a_fresh_counter_starts_at_zero_and_is_created_with_exactly_its_three_keys(
        self, root: Path, every: int, prior: bool, turn: Turn, count: int
    ) -> None:
        assert take_turn(root, every, KEY_A, has_prior_pass=prior) is turn

        assert read_state(root) == {"version": 1, "units_since_canary": count, "last_key": KEY_A}
        assert (root / LOCK_FILE).is_file()

    def test_a_missing_records_directory_is_created_for_the_user_alone(self, tmp_path: Path) -> None:
        records = tmp_path / "deeper" / "records"

        take_turn(records, 2, KEY_A, has_prior_pass=True)

        assert stat.S_IMODE(records.stat().st_mode) == constants.VERIFICATION_DIRECTORY_MODE
        assert (records / STATE_FILE).is_file()

    def test_the_counter_runs_the_whole_cycle_over_a_sequence_of_keys(self, root: Path) -> None:
        keys = [key_of(letter) for letter in "abcdef0"]

        turns = [take_turn(root, 3, key, has_prior_pass=True) for key in keys]

        assert turns == [
            Turn.ORDINARY,
            Turn.ORDINARY,
            Turn.FORCE,
            Turn.ORDINARY,
            Turn.ORDINARY,
            Turn.FORCE,
            Turn.ORDINARY,
        ]
        assert read_state(root) == {"version": 1, "units_since_canary": 1, "last_key": keys[-1]}

    def test_eight_threads_on_eight_distinct_keys_give_exactly_two_turns_and_a_count_of_two(self, root: Path) -> None:
        keys = itertools.count()
        letters = "abcdef01"

        turns = run_in_threads(8, lambda: take_turn(root, 3, key_of(letters[next(keys)]), has_prior_pass=True))

        assert sorted(turn.name for turn in turns) == ["FORCE", "FORCE"] + ["ORDINARY"] * 6
        assert read_state(root)["units_since_canary"] == 2

    UNREADABLE_STATES: ClassVar[dict[str, bytes]] = {
        "not-json": b"{",
        "not-an-object": b"[]",
        "wrong-version": json.dumps({"version": 2, "units_since_canary": 0, "last_key": None}).encode(),
        "boolean-version": json.dumps({"version": True, "units_since_canary": 0, "last_key": None}).encode(),
        "extra-key": json.dumps({"version": 1, "units_since_canary": 0, "last_key": None, "more": 1}).encode(),
        "missing-key": json.dumps({"version": 1, "units_since_canary": 0}).encode(),
        "negative-count": json.dumps({"version": 1, "units_since_canary": -1, "last_key": None}).encode(),
        "fractional-count": json.dumps({"version": 1, "units_since_canary": 1.5, "last_key": None}).encode(),
        "boolean-count": json.dumps({"version": 1, "units_since_canary": True, "last_key": None}).encode(),
        "text-count": json.dumps({"version": 1, "units_since_canary": "1", "last_key": None}).encode(),
        "short-last-key": json.dumps({"version": 1, "units_since_canary": 0, "last_key": "abc"}).encode(),
        "upper-case-last-key": json.dumps({"version": 1, "units_since_canary": 0, "last_key": "A" * 64}).encode(),
        "number-last-key": json.dumps({"version": 1, "units_since_canary": 0, "last_key": 7}).encode(),
        "not-utf8": b"\xff\xfe",
        "over-the-cap": b" " * (constants.VERIFICATION_RECORD_READ_MAX_BYTES + 1),
        "nested-arrays": b"[" * 100000,
        "nested-arrays-at-the-cap": b"[" * constants.VERIFICATION_RECORD_READ_MAX_BYTES,
        "nested-objects": b'{"a":' * 100000,
        "nan-count": b'{"version": 1, "units_since_canary": NaN, "last_key": null}',
        "infinity-count": b'{"version": 1, "units_since_canary": Infinity, "last_key": null}',
        "long-last-key": json.dumps({"version": 1, "units_since_canary": 0, "last_key": KEY_A + "a"}).encode(),
    }

    @pytest.mark.parametrize("name", UNREADABLE_STATES)
    def test_a_counter_that_is_not_exactly_the_three_keys_of_its_kinds_is_unreadable_and_left_alone(
        self, root: Path, name: str
    ) -> None:
        root.mkdir()
        (root / STATE_FILE).write_bytes(self.UNREADABLE_STATES[name])

        with bounded():
            turn = take_turn(root, 1, KEY_A, has_prior_pass=True)

        assert turn is Turn.UNREADABLE
        assert (root / STATE_FILE).read_bytes() == self.UNREADABLE_STATES[name]
        assert not (root / TEMPORARY_FILE).exists()

    HOSTILE_STATE_FILES: ClassVar[dict[str, Callable[[Path], None]]] = {
        "a-pipe": make_a_pipe,
        "a-link": make_a_link_to_the_state,
        "a-link-to-an-endless-device": make_a_link_to_an_endless_device,
        "a-directory": make_a_directory,
    }

    @pytest.mark.parametrize("name", HOSTILE_STATE_FILES)
    def test_a_hostile_file_at_the_counter_path_is_unreadable_at_once_and_stays_as_it_was(
        self, root: Path, name: str
    ) -> None:
        root.mkdir()
        self.HOSTILE_STATE_FILES[name](root / STATE_FILE)
        before = sorted(path.name for path in root.iterdir())

        with bounded():
            turn = take_turn(root, 1, KEY_A, has_prior_pass=True)

        assert turn is Turn.UNREADABLE
        assert sorted(path.name for path in root.iterdir()) == sorted([*before, LOCK_FILE])
        assert not (root / TEMPORARY_FILE).exists()

    @pytest.mark.parametrize("hostile", [LOCK_FILE, TEMPORARY_FILE])
    @pytest.mark.parametrize(
        "make",
        [make_a_pipe, make_a_link_to_the_state, make_a_link_to_an_endless_device, make_a_directory],
        ids=["a-pipe", "a-link", "a-link-to-an-endless-device", "a-directory"],
    )
    def test_a_hostile_file_at_the_lock_or_the_temporary_path_is_unusable_at_once_and_is_never_written_through(
        self, root: Path, hostile: str, make: Callable[[Path], None]
    ) -> None:
        before = write_state(root, 0, KEY_A)
        make(root / hostile)
        target = root / "target.json"
        target_before = target.read_bytes() if target.exists() else None

        with bounded():
            turn = take_turn(root, 1, KEY_B, has_prior_pass=True)

        assert turn is Turn.UNREADABLE
        assert (root / STATE_FILE).read_bytes() == before
        assert (target.read_bytes() if target.exists() else None) == target_before

    def test_a_lock_that_is_not_free_within_the_bound_is_locked_and_nothing_is_written(self, root: Path) -> None:
        before = write_state(root, 2, KEY_A)

        with acquire_flock(root / LOCK_FILE, 0, 0.01, "held by the test"), bounded():
            turn = take_turn(root, 1, KEY_B, has_prior_pass=True, lock_timeout_seconds=0)

        assert turn is Turn.LOCKED
        assert (root / STATE_FILE).read_bytes() == before

    def test_the_lock_is_free_again_after_a_turn(self, root: Path) -> None:
        take_turn(root, 5, KEY_A, has_prior_pass=True)

        with acquire_flock(root / LOCK_FILE, 0, 0.01, "taken after the turn"):
            pass

    def test_the_default_bound_of_the_lock_is_the_constant(self) -> None:
        default = inspect.signature(take_turn).parameters["lock_timeout_seconds"].default

        assert default == constants.VERIFICATION_CANARY_LOCK_TIMEOUT_SECONDS == 10

    def test_an_error_that_the_file_system_raises_skips_the_canary_and_writes_nothing(self, root: Path) -> None:
        before = write_state(root, 0, KEY_A)

        with mock.patch("devbench.verification.canary.atomic_write_text", side_effect=PermissionError("denied")):
            turn = take_turn(root, 1, KEY_B, has_prior_pass=True)

        assert turn is Turn.UNREADABLE
        assert (root / STATE_FILE).read_bytes() == before


def stage_a_tree(check: CommitCheck, name: str) -> None:
    stage(check.repo, f"{name}.txt", f"{name}\n")


def records_root(check: CommitCheck) -> Path:
    return check.workspace / constants.VERIFICATION_RECORDS_DIR_NAME


def state_bytes(check: CommitCheck) -> bytes | None:
    path = records_root(check) / STATE_FILE
    return path.read_bytes() if path.exists() else None


def lines_of(caplog: pytest.LogCaptureFixture, tag: str) -> list[str]:
    return [record.getMessage() for record in caplog.records if tag in record.getMessage()]


class TestThroughTheCheck:
    def test_every_third_tree_with_a_passing_record_runs_the_tier_again_and_no_other_does(
        self, make_check: Callable[..., CommitCheck], tmp_path: Path
    ) -> None:
        counter = tmp_path / "counter"
        check = make_check(commands=(count_to(counter),), canary_every_n_units=3)
        spent = []

        for name in ("one", "two", "three", "four"):
            stage_a_tree(check, name)
            check.record_as_another_consumer()
            before = executions(counter)
            check.call()
            spent.append(executions(counter) - before)

        assert spent == [0, 0, 1, 0]
        assert json.loads((records_root(check) / STATE_FILE).read_text(encoding="utf-8"))["units_since_canary"] == 1

    def test_a_retry_of_the_tree_that_was_forced_runs_nothing_and_counts_nothing(
        self, make_check: Callable[..., CommitCheck], tmp_path: Path
    ) -> None:
        counter = tmp_path / "counter"
        check = make_check(commands=(count_to(counter),), canary_every_n_units=1)
        check.record_as_another_consumer()
        check.call()
        runs, state = executions(counter), state_bytes(check)

        check.call()
        check.call()

        assert (executions(counter), state_bytes(check)) == (runs, state)
        assert check.results() == ["pass", "pass"]

    def test_every_unit_forces_every_tree_that_has_a_record(
        self, make_check: Callable[..., CommitCheck], tmp_path: Path
    ) -> None:
        counter = tmp_path / "counter"
        check = make_check(commands=(count_to(counter),), canary_every_n_units=1)

        for name in ("one", "two", "three"):
            stage_a_tree(check, name)
            check.record_as_another_consumer()
            check.call()

        assert executions(counter) == 6

    def test_a_due_turn_on_a_tree_with_no_passing_record_runs_once_as_an_ordinary_check_and_the_next_tree_is_forced(
        self, make_check: Callable[..., CommitCheck], tmp_path: Path
    ) -> None:
        counter = tmp_path / "counter"
        check = make_check(commands=(count_to(counter),), canary_every_n_units=2)
        stage_a_tree(check, "one")
        check.record_as_another_consumer()
        check.call()
        assert executions(counter) == 1

        stage_a_tree(check, "two")
        check.call()
        assert executions(counter) == 2
        assert check.results() == ["pass", "pass"]
        assert json.loads((records_root(check) / STATE_FILE).read_text(encoding="utf-8"))["units_since_canary"] == 2

        stage_a_tree(check, "three")
        check.record_as_another_consumer()
        assert executions(counter) == 3
        check.call()
        assert executions(counter) == 4

    def test_a_due_turn_on_a_tree_whose_decisive_record_is_a_fail_refuses_without_a_run_and_leaves_the_count_to_grow(
        self, make_check: Callable[..., CommitCheck], tmp_path: Path
    ) -> None:
        counter = tmp_path / "counter"
        check = make_check(commands=(sh(f"echo run >> {counter}; exit 1"),), canary_every_n_units=1)
        check.record_as_another_consumer()

        with pytest.raises(VerificationRefusal) as refusal:
            check.call()

        assert refusal.value.reason == "failed"
        assert executions(counter) == 1
        assert json.loads((records_root(check) / STATE_FILE).read_text(encoding="utf-8"))["units_since_canary"] == 1

    def test_a_flip_from_pass_to_fail_refuses_the_commit_and_is_one_defect_a_disagreement_and_a_history(
        self, make_check: Callable[..., CommitCheck], tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        flag = tmp_path / "flag"
        check = make_check(commands=(sh(f"test ! -e {flag}"),), canary_every_n_units=1)
        check.record_as_another_consumer()
        key = keyed_state(check.request()).key.digest
        flag.touch()
        caplog.set_level(logging.WARNING, logger=COMMIT_LOGGER)

        with pytest.raises(VerificationRefusal) as refusal:
            check.call()

        assert (refusal.value.reason, refusal.value.result) == ("failed", "fail")
        assert lines_of(caplog, constants.VERIFICATION_CANARY_DEFECT_TAG) == [
            f"{constants.VERIFICATION_CANARY_DEFECT_TAG} key={key[:12]} earlier_sequence=1 sequence=2"
        ]
        assert check.results() == ["pass", "fail"]
        contents = stats.read_store(check.store())
        assert stats.disagreeing_sequences(contents.records[key]) == {2}
        assert stats.report_figures([], contents, unscoped=True, share_limit=None, now=NOW).disagreements == 1

        flag.unlink()
        ensure_record(dataclasses.replace(check.request(), no_cache=True), check.store())
        check.call()
        assert check.results() == ["pass", "fail", "pass"]
        assert stats.disagreeing_sequences(stats.read_store(check.store()).records[key]) == {2}

    def test_a_forced_run_that_drifts_is_aborted_and_the_commit_goes_on_the_earlier_pass_with_one_note(
        self, make_check: Callable[..., CommitCheck], tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        flag = tmp_path / "flag"
        check = make_check(commands=(sh(f"if [ -e {flag} ]; then echo drift > drift.txt; fi"),), canary_every_n_units=1)
        check.record_as_another_consumer()
        key = keyed_state(check.request()).key.digest
        flag.touch()
        caplog.set_level(logging.WARNING, logger=COMMIT_LOGGER)

        check.call()

        assert check.results() == ["pass", "aborted"]
        assert lines_of(caplog, constants.VERIFICATION_CANARY_NOTE_TAG) == [
            f"{constants.VERIFICATION_CANARY_NOTE_TAG} key={key[:12]} reason=aborted"
        ]
        assert lines_of(caplog, constants.VERIFICATION_CANARY_DEFECT_TAG) == []

    def test_a_forced_run_that_the_wait_gave_up_on_leaves_the_earlier_pass_in_force_with_one_note(
        self, make_check: Callable[..., CommitCheck], caplog: pytest.LogCaptureFixture
    ) -> None:
        check = make_check(commands=("true",), canary_every_n_units=1)
        check.record_as_another_consumer()
        key = keyed_state(check.request()).key.digest
        caplog.set_level(logging.WARNING, logger=COMMIT_LOGGER)
        real = ensure_record

        def gave_up(request: VerificationRequest, store: RecordStore, **kwargs: Any) -> VerificationOutcome:
            outcome = real(request, store, **kwargs)
            return VerificationOutcome(outcome.key, None, cached=False, waited_seconds=1.0)

        with mock.patch("devbench.verification.commit_check.ensure_record", gave_up):
            check.call()

        assert lines_of(caplog, constants.VERIFICATION_CANARY_NOTE_TAG) == [
            f"{constants.VERIFICATION_CANARY_NOTE_TAG} key={key[:12]} reason=running"
        ]

    def test_an_error_from_the_runner_still_propagates_after_the_forced_attempt_is_recorded(
        self, make_check: Callable[..., CommitCheck]
    ) -> None:
        check = make_check(commands=("true",), canary_every_n_units=1)
        check.record_as_another_consumer()

        with (
            mock.patch("devbench.verification.service.run_commands", side_effect=RuntimeError("runner broke")),
            pytest.raises(RuntimeError, match="runner broke"),
        ):
            check.call()

        assert check.results() == ["pass", "aborted"]

    def test_an_unstaged_path_refuses_before_any_turn_and_the_counter_is_unchanged(
        self, make_check: Callable[..., CommitCheck]
    ) -> None:
        check = make_check(commands=("true",), canary_every_n_units=2)
        check.record_as_another_consumer()
        check.call()
        before = state_bytes(check)
        (check.repo / "unstaged.txt").write_text("not staged\n", encoding="utf-8")

        with (
            mock.patch("devbench.verification.commit_check.take_turn", side_effect=AssertionError("a turn was taken")),
            pytest.raises(VerificationRefusal) as refusal,
        ):
            check.call()

        assert refusal.value.reason == "unstaged"
        assert state_bytes(check) == before

    def test_the_forced_record_carries_the_label_of_the_commit_check(
        self, make_check: Callable[..., CommitCheck]
    ) -> None:
        check = make_check(commands=("true",), canary_every_n_units=1)
        check.record_as_another_consumer()

        check.call()

        (key,) = check.store().keys()
        records = check.store().read_all(key)
        assert [stored.record.unit_id for stored in records] == [
            surfaces.UNIT_ID,
            constants.VERIFICATION_COMMIT_CHECK_UNIT_ID,
        ]

    def test_with_the_key_absent_the_canary_is_not_called_and_no_file_exists(
        self, make_check: Callable[..., CommitCheck]
    ) -> None:
        check = make_check(commands=("true",))
        check.record_as_another_consumer()

        with mock.patch("devbench.verification.commit_check.take_turn", side_effect=AssertionError("a turn was taken")):
            check.call()

        assert sorted(path.name for path in records_root(check).iterdir()) == [check.key_directories()[0].name]

    @pytest.mark.parametrize("configured", OFF_CONFIGURATIONS)
    def test_with_the_feature_off_and_the_key_present_the_canary_is_not_called_and_no_file_exists(
        self, make_check: Callable[..., CommitCheck], configured: str
    ) -> None:
        check = make_check(commands=("true",), canary_every_n_units=1, **OFF_CONFIGURATIONS[configured])

        with mock.patch("devbench.verification.commit_check.take_turn", side_effect=AssertionError("a turn was taken")):
            check.call()

        assert not (check.workspace / ".devbench").exists()

    @pytest.mark.parametrize(
        "make",
        [make_a_pipe, make_a_link_to_the_state, make_a_directory],
        ids=["a-pipe", "a-link", "a-directory"],
    )
    @pytest.mark.parametrize("hostile", [STATE_FILE, LOCK_FILE])
    def test_a_hostile_counter_file_never_blocks_or_refuses_a_commit_and_is_noted_once(
        self,
        make_check: Callable[..., CommitCheck],
        caplog: pytest.LogCaptureFixture,
        hostile: str,
        make: Callable[[Path], None],
    ) -> None:
        check = make_check(commands=("true",), canary_every_n_units=1)
        check.record_as_another_consumer()
        key = keyed_state(check.request()).key.digest
        make(records_root(check) / hostile)
        caplog.set_level(logging.WARNING, logger=COMMIT_LOGGER)

        with bounded():
            check.call()

        assert lines_of(caplog, constants.VERIFICATION_CANARY_NOTE_TAG) == [
            f"{constants.VERIFICATION_CANARY_NOTE_TAG} key={key[:12]} reason=counter_unreadable"
        ]
        assert check.results() == ["pass"]

    @pytest.mark.parametrize(
        "hostile",
        [b"[" * 100000, b"[" * constants.VERIFICATION_RECORD_READ_MAX_BYTES],
        ids=["nested-arrays", "nested-arrays-at-the-cap"],
    )
    def test_a_counter_nested_beyond_what_the_interpreter_reads_never_blocks_or_refuses_a_commit_and_is_noted_once(
        self, make_check: Callable[..., CommitCheck], caplog: pytest.LogCaptureFixture, hostile: bytes
    ) -> None:
        check = make_check(commands=("true",), canary_every_n_units=1)
        check.record_as_another_consumer()
        key = keyed_state(check.request()).key.digest
        (records_root(check) / STATE_FILE).write_bytes(hostile)
        caplog.set_level(logging.WARNING, logger=COMMIT_LOGGER)

        with bounded():
            check.call()

        assert check.results() == ["pass"]
        assert lines_of(caplog, constants.VERIFICATION_CANARY_NOTE_TAG) == [
            f"{constants.VERIFICATION_CANARY_NOTE_TAG} key={key[:12]} reason=counter_unreadable"
        ]
        assert state_bytes(check) == hostile
        assert not (records_root(check) / TEMPORARY_FILE).exists()

    @pytest.mark.parametrize("kind", ["no-record", "an-aborted-record"])
    def test_a_forced_run_whose_state_moved_is_refused_as_moved_and_the_earlier_pass_does_not_replace_it(
        self, make_check: Callable[..., CommitCheck], caplog: pytest.LogCaptureFixture, kind: str
    ) -> None:
        check = make_check(commands=("true",), canary_every_n_units=1)
        check.record_as_another_consumer()
        other = key_of("f")
        stored = None if kind == "no-record" else StoredRecord(2, make_record(key=other, sequence=2, result="aborted"))
        moved = VerificationOutcome(other, stored, cached=False, waited_seconds=0.0)
        caplog.set_level(logging.WARNING, logger=COMMIT_LOGGER)

        with (
            mock.patch("devbench.verification.commit_check.ensure_record", lambda request, store, **kwargs: moved),
            pytest.raises(VerificationRefusal) as refusal,
        ):
            check.call()

        assert refusal.value.reason == constants.VERIFICATION_REFUSAL_MOVED
        assert lines_of(caplog, constants.VERIFICATION_CANARY_NOTE_TAG) == []

    def test_a_counter_that_stays_locked_is_noted_once_and_the_commit_goes_on(
        self, make_check: Callable[..., CommitCheck], caplog: pytest.LogCaptureFixture
    ) -> None:
        check = make_check(commands=("true",), canary_every_n_units=1)
        check.record_as_another_consumer()
        key = keyed_state(check.request()).key.digest
        caplog.set_level(logging.WARNING, logger=COMMIT_LOGGER)
        patient = functools.partial(take_turn, lock_timeout_seconds=0)

        with (
            acquire_flock(records_root(check) / LOCK_FILE, 0, 0.01, "held by the test"),
            mock.patch("devbench.verification.commit_check.take_turn", patient),
            bounded(),
        ):
            check.call()

        assert lines_of(caplog, constants.VERIFICATION_CANARY_NOTE_TAG) == [
            f"{constants.VERIFICATION_CANARY_NOTE_TAG} key={key[:12]} reason=counter_locked"
        ]
        assert check.results() == ["pass"]

    def test_the_canary_writes_no_marker_no_comment_and_nothing_to_standard_output(
        self, make_check: Callable[..., CommitCheck], capsys: pytest.CaptureFixture[str]
    ) -> None:
        check = make_check(commands=("true",), canary_every_n_units=1)
        check.record_as_another_consumer()

        check.call()

        captured = capsys.readouterr()
        assert (captured.out, captured.err) == ("", "")
        assert sorted(path.name for path in records_root(check).iterdir()) == sorted(
            [*check.store().keys(), STATE_FILE, LOCK_FILE]
        )

    def test_the_forced_request_is_the_request_of_the_check_run_again_and_nothing_else(
        self, make_check: Callable[..., CommitCheck]
    ) -> None:
        check = make_check(commands=("true",), canary_every_n_units=1)
        check.record_as_another_consumer()
        seen: list[VerificationRequest] = []
        real = ensure_record

        def watching(request: VerificationRequest, store: RecordStore, **kwargs: Any) -> VerificationOutcome:
            seen.append(request)
            return real(request, store, **kwargs)

        with mock.patch("devbench.verification.commit_check.ensure_record", watching):
            check.call()

        (forced,) = seen
        assert forced.no_cache is True
        assert forced.unit_id == constants.VERIFICATION_COMMIT_CHECK_UNIT_ID
        assert forced.tier == constants.VERIFICATION_TIER_FULL
