"""The service: serve a record when one exists, run the tier once per code state, recover from a dead runner."""

from __future__ import annotations

import contextlib
import dataclasses
import importlib.metadata
import os
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from test_verification.conftest import (
    FIRST_UNIT,
    SECOND_UNIT,
    WAIT_SECONDS,
    count_to,
    executions,
    sh,
    wait_for,
)

from devbench.constants import (
    VERIFICATION_DRIFT_PATHS_MAX,
    VERIFICATION_KILL_GRACE_SECONDS,
    VERIFICATION_WAIT_GRACE_SECONDS,
)
from devbench.utils.locking import acquire_flock
from devbench.verification import service
from devbench.verification.runner import RunOutcome
from devbench.verification.service import VerificationOutcome, VerificationRequest, ensure_record
from devbench.verification.state import compute_code_state
from devbench.verification.store import RecordStore, RunningMarker, StoredRecord

LONG_ENOUGH_TO_MEASURE = "sleep 0.4"
MEASURABLE_SECONDS = 0.3


def make_request(repo: Path, commands: Sequence[str], **changes: Any) -> VerificationRequest:
    fields: dict[str, Any] = {
        "repo": "org/repo",
        "tier": "full",
        "unit_id": FIRST_UNIT,
        "checkout_path": repo,
        "toplevel": repo,
        "owned_paths": (),
        "commands": tuple(commands),
        "key_files": (),
        "exclude": (),
        "timeout_seconds": WAIT_SECONDS,
        "no_cache": False,
    }
    return VerificationRequest(**{**fields, **changes})


def stored_of(outcome: VerificationOutcome) -> StoredRecord:
    assert outcome.stored is not None
    return outcome.stored


def wait_until(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while not condition():
        assert time.monotonic() < deadline, f"{what} never happened"
        time.sleep(0.02)


class Arrivals:
    """Releases a latch file once ``expected`` callers have reached the lock, so that they really overlap."""

    def __init__(self, expected: int, release: Path) -> None:
        self._expected = expected
        self._release = release
        self._guard = threading.Lock()
        self._count = 0

    def wrap(
        self, real: Callable[..., contextlib.AbstractContextManager[None]]
    ) -> Callable[..., contextlib.AbstractContextManager[None]]:
        @contextlib.contextmanager
        def arriving(*args: Any, **kwargs: Any) -> Iterator[None]:
            with self._guard:
                self._count += 1
                if self._count == self._expected:
                    self._release.touch()
            with real(*args, **kwargs):
                yield

        return arriving


def run_in_threads(count: int, call: Callable[[], VerificationOutcome]) -> list[VerificationOutcome]:
    barrier = threading.Barrier(count)

    def start() -> VerificationOutcome:
        barrier.wait(timeout=WAIT_SECONDS)
        return call()

    with ThreadPoolExecutor(max_workers=count) as pool:
        futures = [pool.submit(start) for _ in range(count)]
        return [future.result(timeout=WAIT_SECONDS * 2) for future in futures]


def test_a_pass_is_a_hit_and_runs_nothing(tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path) -> None:
    counter = tmp_path / "counter"
    request = make_request(tmp_repo_dir, [count_to(counter)])

    first = ensure_record(request, record_store)
    second = ensure_record(request, record_store)

    assert (first.cached, stored_of(first).record.result) == (False, "pass")
    assert (second.cached, second.stored) == (True, first.stored)
    assert executions(counter) == 1


@pytest.mark.usefixtures("usual_umask")
def test_what_a_run_leaves_on_disk_is_private_to_its_owner(tmp_repo_dir: Path, record_store: RecordStore) -> None:
    outcome = ensure_record(make_request(tmp_repo_dir, [sh("echo printed")]), record_store)

    directory = record_store.key_dir(outcome.key)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE((directory / "0001.log").stat().st_mode) == 0o600
    assert stat.S_IMODE((directory / "0001.json").stat().st_mode) == 0o444


def test_a_fail_is_served_without_a_rerun(tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path) -> None:
    counter = tmp_path / "counter"
    request = make_request(tmp_repo_dir, [sh(f"echo run >> {counter}; exit 3")])

    first = ensure_record(request, record_store)
    second = ensure_record(request, record_store)

    record = stored_of(first).record
    assert (record.result, record.exit_code, record.failed_command_index) == ("fail", 3, 0)
    assert (second.cached, second.stored) == (True, first.stored)
    assert executions(counter) == 1


def test_no_cache_runs_again_and_keeps_both_records(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    request = make_request(tmp_repo_dir, [count_to(counter)])

    first = ensure_record(request, record_store)
    again = ensure_record(dataclasses.replace(request, no_cache=True), record_store)

    assert (again.cached, executions(counter)) == (False, 2)
    assert [stored.sequence for stored in record_store.read_all(first.key)] == [1, 2]
    assert stored_of(first).record.log != stored_of(again).record.log


def test_aborted_never_satisfies_and_never_overrides(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    sleeps_the_first_time = sh(f"echo run >> {counter}; if [ $(wc -l < {counter}) -le 1 ]; then sleep 20; fi")
    request = make_request(tmp_repo_dir, [sleeps_the_first_time], timeout_seconds=1)

    timed_out = ensure_record(request, record_store)
    ran_again = ensure_record(dataclasses.replace(request, timeout_seconds=WAIT_SECONDS), record_store)

    assert (stored_of(timed_out).record.result, stored_of(timed_out).record.abort_reason) == ("aborted", "timeout")
    assert (ran_again.cached, stored_of(ran_again).record.result) == (False, "pass")
    assert executions(counter) == 2

    sequence = record_store.next_sequence(ran_again.key)
    record_store.write(
        ran_again.key,
        sequence,
        dataclasses.replace(
            stored_of(ran_again).record,
            result="aborted",
            abort_reason="timeout",
            exit_code=None,
            log=record_store.relative_log(ran_again.key, sequence),
        ),
    )
    served = ensure_record(request, record_store)

    assert (served.cached, served.stored) == (True, ran_again.stored)
    assert executions(counter) == 2


def test_waiters_share_the_result_even_when_aborted(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counter = tmp_path / "counter"
    release = tmp_path / "release"
    drifting = sh(f"echo run >> {counter}; {wait_for(release)} && {LONG_ENOUGH_TO_MEASURE} && touch created.txt")
    request = make_request(tmp_repo_dir, [drifting])
    monkeypatch.setattr(service, "acquire_flock", Arrivals(2, release).wrap(service.acquire_flock))

    first, second = run_in_threads(2, lambda: ensure_record(request, record_store))

    assert executions(counter) == 1
    assert first.stored == second.stored
    assert (stored_of(first).record.result, stored_of(first).record.abort_reason) == ("aborted", "state_changed")
    assert (first.cached, second.cached) == (False, False)
    assert max(first.waited_seconds, second.waited_seconds) >= MEASURABLE_SECONDS


def test_eight_threads_on_one_key_execute_once(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counter = tmp_path / "counter"
    release = tmp_path / "release"
    slow = sh(f"echo run >> {counter}; {wait_for(release)} && {LONG_ENOUGH_TO_MEASURE}")
    request = make_request(tmp_repo_dir, [slow])
    monkeypatch.setattr(service, "acquire_flock", Arrivals(8, release).wrap(service.acquire_flock))

    outcomes = run_in_threads(8, lambda: ensure_record(request, record_store))

    assert executions(counter) == 1
    assert sum(outcome.waited_seconds >= MEASURABLE_SECONDS for outcome in outcomes) == 7
    assert all(outcome.stored == outcomes[0].stored for outcome in outcomes)
    assert stored_of(outcomes[0]).record.result == "pass"
    assert [stored.sequence for stored in record_store.read_all(outcomes[0].key)] == [1]


def test_a_caller_that_waited_for_the_lock_and_then_ran_says_how_long_it_waited(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = make_request(tmp_repo_dir, [count_to(tmp_path / "counter")])
    key = ensure_record(request, record_store).key
    arrived = tmp_path / "arrived"
    monkeypatch.setattr(service, "acquire_flock", Arrivals(1, arrived).wrap(service.acquire_flock))

    with ThreadPoolExecutor(max_workers=1) as pool:
        with acquire_flock(record_store.lock_path(key), WAIT_SECONDS, 0.02, "held by the test"):
            future = pool.submit(ensure_record, dataclasses.replace(request, no_cache=True), record_store)
            wait_until(arrived.exists, "the caller reaching the lock")
            time.sleep(0.4)
        outcome = future.result(timeout=WAIT_SECONDS)

    assert (outcome.cached, stored_of(outcome).sequence) == (False, 2)
    assert outcome.waited_seconds >= MEASURABLE_SECONDS


def test_the_wait_and_the_kill_grace_default_to_the_documented_numbers(
    tmp_repo_dir: Path, record_store: RecordStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[float] = []
    graces: list[float] = []
    take_the_lock = service.acquire_flock
    run_the_commands = service.run_commands

    def spy_on_the_lock(path: Path, timeout_seconds: float, poll_seconds: float, description: str) -> Any:
        waits.append(timeout_seconds)
        return take_the_lock(path, timeout_seconds, poll_seconds, description)

    def spy_on_the_runner(*args: Any, **kwargs: Any) -> RunOutcome:
        graces.append(kwargs["kill_grace_seconds"])
        return run_the_commands(*args, **kwargs)

    monkeypatch.setattr(service, "acquire_flock", spy_on_the_lock)
    monkeypatch.setattr(service, "run_commands", spy_on_the_runner)

    ensure_record(make_request(tmp_repo_dir, [sh("true")], timeout_seconds=7), record_store)

    assert waits == [7 + VERIFICATION_WAIT_GRACE_SECONDS]
    assert graces == [VERIFICATION_KILL_GRACE_SECONDS]


def test_different_keys_run_in_parallel(tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path) -> None:
    started_a = tmp_path / "started-a"
    started_b = tmp_path / "started-b"
    command_a = sh(f"touch {started_a}; {wait_for(started_b)}")
    command_b = sh(f"touch {started_b}; {wait_for(started_a)}")
    requests = [make_request(tmp_repo_dir, [command_a]), make_request(tmp_repo_dir, [command_b])]
    barrier = threading.Barrier(2)

    def run(request: VerificationRequest) -> VerificationOutcome:
        barrier.wait(timeout=WAIT_SECONDS)
        return ensure_record(request, record_store)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [future.result(timeout=WAIT_SECONDS * 2) for future in [pool.submit(run, r) for r in requests]]

    assert outcomes[0].key != outcomes[1].key
    assert [stored_of(outcome).record.result for outcome in outcomes] == ["pass", "pass"]


def test_a_record_is_reusable_across_units(tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path) -> None:
    counter = tmp_path / "counter"
    request = make_request(tmp_repo_dir, [count_to(counter)])

    first = ensure_record(request, record_store)
    second = ensure_record(dataclasses.replace(request, unit_id=SECOND_UNIT), record_store)

    assert second.cached
    assert stored_of(second).record.unit_id == FIRST_UNIT
    assert second.stored == first.stored
    assert executions(counter) == 1


def test_the_record_names_the_state_and_the_run(tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path) -> None:
    (tmp_repo_dir / "README.md").write_text("# Edited\n", encoding="utf-8")
    state = compute_code_state(tmp_repo_dir, [])
    request = make_request(tmp_repo_dir, [sh(f"echo hello; {LONG_ENOUGH_TO_MEASURE}")])

    outcome = ensure_record(request, record_store)

    stored = stored_of(outcome)
    record = stored.record
    assert record.key == outcome.key
    assert record.key_components["staged_tree"] == state.staged_tree
    assert record.key_components["worktree_tree"] == state.worktree_tree
    assert (record.repo, record.tier, record.unit_id) == ("org/repo", "full", FIRST_UNIT)
    assert record.commands == list(request.commands)
    assert (record.exit_code, record.failed_command_index, record.drift_paths, record.orphan_possible) == (
        0,
        None,
        [],
        False,
    )
    assert record.devbench_version == importlib.metadata.version("devbench")
    assert len(record.host_load_start) == 3
    assert datetime.fromisoformat(record.ended_at) >= datetime.fromisoformat(record.started_at)
    assert record.duration_seconds >= MEASURABLE_SECONDS
    assert (tmp_path / "records" / record.log).read_text(encoding="utf-8") == "hello\n"
    assert record.log == record_store.relative_log(outcome.key, stored.sequence)


def test_the_running_marker_names_the_run_while_it_lasts(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path
) -> None:
    started = tmp_path / "started"
    release = tmp_path / "release"
    request = make_request(tmp_repo_dir, [sh(f"touch {started}; {wait_for(release)}")])

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(ensure_record, request, record_store)
        wait_until(started.exists, "the command starting")
        (key,) = [path.name for path in (tmp_path / "records").iterdir()]
        wait_until(lambda: getattr(record_store.read_running(key), "process_group", None) is not None, "the group id")
        marker = record_store.read_running(key)
        release.touch()
        outcome = future.result(timeout=WAIT_SECONDS)

    assert marker is not None
    assert (marker.sequence, marker.unit_id, marker.tier) == (1, FIRST_UNIT, "full")
    assert marker.runner_pid == os.getpid()
    assert len(marker.host_load_start) == 3
    assert record_store.read_running(outcome.key) is None


def test_a_command_that_creates_an_unignored_file_aborts_the_run(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    request = make_request(tmp_repo_dir, [sh(f"echo run >> {counter}; echo x > created.txt")])

    outcome = ensure_record(request, record_store)

    record = stored_of(outcome).record
    assert (record.result, record.abort_reason, record.exit_code) == ("aborted", "state_changed", 0)
    assert record.drift_paths == ["created.txt"]

    (tmp_repo_dir / "created.txt").unlink()
    again = ensure_record(request, record_store)

    assert (again.key, again.cached, executions(counter)) == (outcome.key, False, 2)
    assert [stored.sequence for stored in record_store.read_all(outcome.key)] == [1, 2]


def test_a_command_that_edits_a_tracked_file_aborts_the_run(tmp_repo_dir: Path, record_store: RecordStore) -> None:
    outcome = ensure_record(make_request(tmp_repo_dir, [sh("echo more >> README.md")]), record_store)

    record = stored_of(outcome).record
    assert (record.result, record.abort_reason, record.drift_paths) == ("aborted", "state_changed", ["README.md"])


def test_a_change_made_by_another_thread_while_the_command_runs_aborts_the_run(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path
) -> None:
    started = tmp_path / "started"
    release = tmp_path / "release"
    request = make_request(tmp_repo_dir, [sh(f"touch {started}; {wait_for(release)}")])

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(ensure_record, request, record_store)
        wait_until(started.exists, "the command starting")
        (tmp_repo_dir / "intruder.txt").write_text("from outside\n", encoding="utf-8")
        release.touch()
        outcome = future.result(timeout=WAIT_SECONDS)

    record = stored_of(outcome).record
    assert (record.result, record.abort_reason, record.exit_code) == ("aborted", "state_changed", 0)
    assert record.drift_paths == ["intruder.txt"]


def test_a_stash_push_and_pop_that_ends_in_the_same_tree_is_not_aborted(
    tmp_repo_dir: Path, record_store: RecordStore
) -> None:
    (tmp_repo_dir / "README.md").write_text("# Edited before the run\n", encoding="utf-8")
    request = make_request(tmp_repo_dir, [sh("git stash push -q -- README.md && git stash pop -q")])

    outcome = ensure_record(request, record_store)

    record = stored_of(outcome).record
    assert (record.result, record.abort_reason, record.drift_paths) == ("pass", None, [])


def test_the_drift_paths_are_capped(tmp_repo_dir: Path, record_store: RecordStore) -> None:
    created = VERIFICATION_DRIFT_PATHS_MAX + 5
    outcome = ensure_record(
        make_request(tmp_repo_dir, [sh(f"for i in $(seq 1 {created}); do echo x > file-$i.txt; done")]), record_store
    )

    record = stored_of(outcome).record
    assert record.abort_reason == "state_changed"
    assert len(record.drift_paths) == VERIFICATION_DRIFT_PATHS_MAX
    assert all(path.startswith("file-") for path in record.drift_paths)


def test_a_failing_run_whose_state_drifted_keeps_its_exit_code(tmp_repo_dir: Path, record_store: RecordStore) -> None:
    outcome = ensure_record(make_request(tmp_repo_dir, [sh("echo x > created.txt; exit 4")]), record_store)

    record = stored_of(outcome).record
    assert (record.result, record.abort_reason, record.exit_code, record.failed_command_index) == (
        "aborted",
        "state_changed",
        4,
        0,
    )


def seeded_marker(**changes: Any) -> RunningMarker:
    fields: dict[str, Any] = {
        "sequence": 2,
        "started_at": "2026-01-02T03:04:05+00:00",
        "unit_id": "EX-OLD",
        "tier": "full",
        "runner_pid": 1,
        "host_load_start": [0.5, 0.5, 0.5],
        "process_group": None,
    }
    return RunningMarker(**{**fields, **changes})


def leave_a_dead_run(record_store: RecordStore, key: str, marker: RunningMarker) -> None:
    record_store.write_running(key, marker)
    record_store.log_path(key, marker.sequence).write_text("partial output\n", encoding="utf-8")


def first_pass(request: VerificationRequest, record_store: RecordStore) -> str:
    return ensure_record(request, record_store).key


def test_a_stale_running_marker_is_reaped_as_runner_died(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    request = make_request(tmp_repo_dir, [count_to(counter)])
    key = first_pass(request, record_store)
    marker = seeded_marker()
    leave_a_dead_run(record_store, key, marker)

    outcome = ensure_record(dataclasses.replace(request, no_cache=True), record_store)

    reaped, ran = record_store.read_all(key)[1:]
    assert (reaped.sequence, ran.sequence) == (2, 3)
    assert stored_of(outcome) == ran
    assert (reaped.record.result, reaped.record.abort_reason, reaped.record.orphan_possible) == (
        "aborted",
        "runner_died",
        False,
    )
    assert (reaped.record.unit_id, reaped.record.started_at, reaped.record.host_load_start) == (
        "EX-OLD",
        marker.started_at,
        marker.host_load_start,
    )
    assert reaped.record.log == record_store.relative_log(key, 2)
    assert reaped.record.duration_seconds > 0
    assert (reaped.record.exit_code, reaped.record.failed_command_index, reaped.record.drift_paths) == (None, None, [])
    assert (ran.record.result, executions(counter)) == ("pass", 2)
    assert record_store.read_running(key) is None


def test_a_dead_run_that_already_has_its_record_only_loses_its_marker(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path
) -> None:
    request = make_request(tmp_repo_dir, [count_to(tmp_path / "counter")])
    key = first_pass(request, record_store)
    record_store.write_running(key, seeded_marker(sequence=1))

    ensure_record(dataclasses.replace(request, no_cache=True), record_store)

    assert [(stored.sequence, stored.record.result) for stored in record_store.read_all(key)] == [
        (1, "pass"),
        (2, "pass"),
    ]
    assert record_store.read_running(key) is None


def test_the_reaper_signals_no_process(
    tmp_repo_dir: Path,
    record_store: RecordStore,
    tmp_path: Path,
    process_is_running: Callable[[int], bool],
) -> None:
    request = make_request(tmp_repo_dir, [count_to(tmp_path / "counter")])
    key = first_pass(request, record_store)
    survivor = subprocess.Popen(["sleep", str(WAIT_SECONDS)], start_new_session=True)
    try:
        leave_a_dead_run(record_store, key, seeded_marker(process_group=survivor.pid))

        ensure_record(dataclasses.replace(request, no_cache=True), record_store)

        reaped = record_store.read_all(key)[1].record
        assert (reaped.abort_reason, reaped.orphan_possible) == ("runner_died", True)
        assert process_is_running(survivor.pid)
    finally:
        survivor.kill()
        survivor.wait()


def test_a_dead_run_whose_group_is_gone_is_not_an_orphan(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path
) -> None:
    request = make_request(tmp_repo_dir, [count_to(tmp_path / "counter")])
    key = first_pass(request, record_store)
    gone = subprocess.Popen(["true"], start_new_session=True)
    gone.wait()
    leave_a_dead_run(record_store, key, seeded_marker(process_group=gone.pid))

    ensure_record(dataclasses.replace(request, no_cache=True), record_store)

    assert record_store.read_all(key)[1].record.orphan_possible is False


def test_a_crash_is_recorded_as_aborted_and_raised_again(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(*args: Any, **kwargs: Any) -> RunOutcome:
        raise RuntimeError("boom")

    monkeypatch.setattr(service, "run_commands", explode)
    request = make_request(tmp_repo_dir, [sh("true")])

    with pytest.raises(RuntimeError, match="boom"):
        ensure_record(request, record_store)

    (key,) = [path.name for path in (tmp_path / "records").iterdir()]
    (stored,) = record_store.read_all(key)
    assert (stored.record.result, stored.record.abort_reason, stored.record.exit_code) == ("aborted", "crashed", None)
    assert record_store.log_path(key, stored.sequence).is_file()
    assert record_store.read_running(key) is None


@pytest.mark.parametrize(
    "outcome",
    [
        RunOutcome("aborted", "interrupted", None, None),
        RunOutcome("aborted", "timeout", None, None),
        RunOutcome("fail", None, 7, 1),
    ],
    ids=["interrupted", "timeout", "fail"],
)
def test_the_outcome_of_the_runner_is_recorded_as_it_is(
    tmp_repo_dir: Path, record_store: RecordStore, monkeypatch: pytest.MonkeyPatch, outcome: RunOutcome
) -> None:
    monkeypatch.setattr(service, "run_commands", lambda *args, **kwargs: outcome)

    served = ensure_record(make_request(tmp_repo_dir, [sh("true")]), record_store)

    record = stored_of(served).record
    assert RunOutcome(record.result, record.abort_reason, record.exit_code, record.failed_command_index) == outcome


def test_a_caller_that_waits_past_the_bound_gets_no_record(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    request = make_request(tmp_repo_dir, [count_to(counter)], timeout_seconds=1)
    key = first_pass(request, record_store)

    with acquire_flock(record_store.lock_path(key), WAIT_SECONDS, 0.02, "held by the test"):
        outcome = ensure_record(dataclasses.replace(request, no_cache=True), record_store, wait_grace_seconds=0)

    assert (outcome.key, outcome.stored, outcome.cached) == (key, None, False)
    assert outcome.waited_seconds >= 1
    assert executions(counter) == 1
