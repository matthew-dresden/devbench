"""The read-only lookup: what a code state's records say, found without running anything or writing anything."""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from test_verification.conftest import (
    WAIT_SECONDS,
    bounded,
    count_to,
    executions,
    make_request,
    sh,
    unmerge_a_path,
)

from devbench.utils.locking import acquire_flock
from devbench.verification import lookup
from devbench.verification.lookup import look_up
from devbench.verification.service import VerificationRequest, ensure_record, keyed_state
from devbench.verification.store import RecordStore, VerificationRecord

OBJECT_KEYS = ["tier", "status", "key", "cached", "duration_seconds", "log", "request"]
REQUEST_TEXT = "uv run devbench run-tests EX-F1-S1-T1"
CODE_STATE_ERROR = "the code state could not be computed"
RECORD_ERROR = "a record of this code state could not be read"
# The duration that the record of attempt N holds, and what the lookup reports for it: one decimal.
DURATIONS = {1: (1.26, 1.3), 2: (2.26, 2.3), 3: (3.26, 3.3)}


def forge(store: RecordStore, request: VerificationRequest, sequence: int, result: str) -> None:
    """Write attempt ``sequence`` of the request's code state with ``result``, without running anything."""
    key = keyed_state(request).key
    aborted = result == "aborted"
    store.write(
        key.digest,
        sequence,
        VerificationRecord(
            record_version=1,
            key=key.digest,
            key_version=1,
            repo=request.repo,
            tier=request.tier,
            key_components=key.components.to_document(),
            commands=list(request.commands),
            result=result,
            abort_reason="timeout" if aborted else None,
            exit_code=None if aborted else int(result == "fail"),
            failed_command_index=None,
            drift_paths=[],
            orphan_possible=False,
            started_at="2026-01-02T03:04:05+00:00",
            ended_at="2026-01-02T03:04:06+00:00",
            duration_seconds=DURATIONS[sequence][0],
            log=store.relative_log(key.digest, sequence),
            unit_id=request.unit_id,
            host_load_start=[0.1, 0.2, 0.3],
            devbench_version="test",
        ),
    )


@contextlib.contextmanager
def lock_held_by_a_run(store: RecordStore, key: str) -> Iterator[None]:
    """Hold the lock of ``key`` as a run does; a probe that waits for it fails the block instead of hanging it."""
    store.ensure_key_dir(key)
    with acquire_flock(store.lock_path(key), WAIT_SECONDS, 0.02, "held by the test"), bounded():
        yield


def digest_of(request: VerificationRequest) -> str:
    return keyed_state(request).key.digest


def test_a_state_nobody_has_verified_is_none_and_nothing_is_created(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path
) -> None:
    request = make_request(tmp_repo_dir, [sh("true")])
    before = sorted(path.name for path in tmp_path.iterdir())

    found = look_up(request, record_store, tmp_path)

    assert found == {
        "tier": "full",
        "status": "none",
        "key": digest_of(request)[:12],
        "cached": None,
        "duration_seconds": None,
        "log": None,
        "request": REQUEST_TEXT,
    }
    assert list(found) == OBJECT_KEYS
    assert sorted(path.name for path in tmp_path.iterdir()) == before
    assert not (tmp_path / "records").exists()


def test_a_read_runs_no_declared_command(tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path) -> None:
    counter = tmp_path / "counter"
    request = make_request(tmp_repo_dir, [count_to(counter)])

    look_up(request, record_store, tmp_path)
    look_up(request, record_store, tmp_path)

    assert executions(counter) == 0


@pytest.mark.parametrize(
    ("command", "status", "cached"),
    [(sh("true"), "pass", True), (sh("exit 3"), "fail", True)],
    ids=["pass", "fail"],
)
def test_a_decisive_record_is_reported_with_the_numbers_of_the_run(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path, command: str, status: str, cached: bool
) -> None:
    request = make_request(tmp_repo_dir, [command])
    outcome = ensure_record(request, record_store)
    assert outcome.stored is not None

    found = look_up(request, record_store, tmp_path)

    assert list(found) == OBJECT_KEYS
    assert (found["tier"], found["status"], found["cached"]) == ("full", status, cached)
    assert found["key"] == outcome.key[:12]
    assert found["duration_seconds"] == float(f"{outcome.stored.record.duration_seconds:.1f}")
    assert found["log"] == f"records/{outcome.key}/0001.log"
    assert found["request"] == REQUEST_TEXT


# What the records of one state and a run in flight make of it: the sequences, in order, as they were written, whether
# a run holds the lock, and the status, ``cached`` and the attempt the answer is read from.
PRECEDENCE = [
    pytest.param([], False, "none", None, None, id="no-record"),
    pytest.param([], True, "running", False, None, id="a-run-and-no-record"),
    pytest.param(["pass"], False, "pass", True, 1, id="a-pass"),
    pytest.param(["fail"], False, "fail", True, 1, id="a-fail"),
    pytest.param(["aborted"], False, "aborted", False, 1, id="only-an-aborted-record"),
    pytest.param(["aborted", "aborted"], False, "aborted", False, 2, id="the-newest-of-two-aborted"),
    pytest.param(["pass", "aborted"], False, "pass", True, 1, id="a-pass-is-not-overridden-by-an-abort"),
    pytest.param(["fail", "aborted"], False, "fail", True, 1, id="a-fail-is-not-overridden-by-an-abort"),
    pytest.param(["fail", "pass"], False, "pass", True, 2, id="the-newest-decisive-record-wins-a-pass"),
    pytest.param(["pass", "fail"], False, "fail", True, 2, id="the-newest-decisive-record-wins-a-fail"),
    pytest.param(["aborted"], True, "running", False, None, id="a-run-beats-an-abort"),
    pytest.param(["pass"], True, "pass", True, 1, id="a-pass-beats-a-run"),
    pytest.param(["fail", "aborted"], True, "fail", True, 1, id="a-fail-beats-a-run"),
]


@pytest.mark.parametrize(("results", "held", "status", "cached", "source"), PRECEDENCE)
def test_the_status_follows_the_precedence_and_reads_the_numbers_of_its_record(
    tmp_repo_dir: Path,
    record_store: RecordStore,
    tmp_path: Path,
    results: list[str],
    held: bool,
    status: str,
    cached: bool | None,
    source: int | None,
) -> None:
    request = make_request(tmp_repo_dir, [sh("true")])
    for sequence, result in enumerate(results, start=1):
        forge(record_store, request, sequence, result)
    digest = digest_of(request)

    with lock_held_by_a_run(record_store, digest) if held else contextlib.nullcontext():
        found = look_up(request, record_store, tmp_path)

    assert list(found) == OBJECT_KEYS
    assert (found["status"], found["cached"]) == (status, cached)
    assert found["key"] == digest[:12]
    assert found["duration_seconds"] == (None if source is None else DURATIONS[source][1])
    assert found["log"] == (None if source is None else f"records/{digest}/000{source}.log")


def test_the_key_is_the_one_a_run_writes_even_with_owned_paths_and_excludes(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path
) -> None:
    (tmp_repo_dir / "owned").mkdir()
    (tmp_repo_dir / "owned" / "written.txt").write_text("devbench wrote this\n", encoding="utf-8")
    (tmp_repo_dir / "scratch.tmp").write_text("declared as excluded\n", encoding="utf-8")
    request = make_request(tmp_repo_dir, [sh("true")], owned_paths=("owned",), exclude=("*.tmp",))
    outcome = ensure_record(request, record_store)

    found = look_up(request, record_store, tmp_path)

    assert (found["status"], found["key"]) == ("pass", outcome.key[:12])


def test_an_edit_to_the_code_makes_a_new_state_with_nothing_recorded(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path
) -> None:
    request = make_request(tmp_repo_dir, [sh("true")])
    outcome = ensure_record(request, record_store)
    (tmp_repo_dir / "README.md").write_text("# Edited\n", encoding="utf-8")

    found = look_up(request, record_store, tmp_path)

    assert (found["status"], found["cached"], found["log"]) == ("none", None, None)
    assert found["key"] != outcome.key[:12]


def test_a_look_does_not_wait_for_a_run_and_leaves_the_lock_free(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path
) -> None:
    request = make_request(tmp_repo_dir, [sh("true")])
    forge(record_store, request, 1, "aborted")
    digest = digest_of(request)

    with lock_held_by_a_run(record_store, digest):
        assert look_up(request, record_store, tmp_path)["status"] == "running"

    assert look_up(request, record_store, tmp_path)["status"] == "aborted"
    with acquire_flock(record_store.lock_path(digest), 0, 0.02, "a look left the lock held"):
        pass


def test_the_lock_probe_is_false_without_a_key_directory_and_creates_nothing(record_store: RecordStore) -> None:
    key = "0" * 64

    assert record_store.lock_is_held(key) is False
    assert not record_store.key_dir(key).parent.exists()


def test_the_lock_probe_is_false_without_a_lock_file_and_creates_none(record_store: RecordStore) -> None:
    record_store.ensure_key_dir("a" * 64)

    assert record_store.lock_is_held("a" * 64) is False
    assert list(record_store.key_dir("a" * 64).iterdir()) == []


def test_the_lock_probe_is_true_while_a_holder_has_the_lock_and_false_after_it_lets_go(
    record_store: RecordStore,
) -> None:
    key = "b" * 64
    with lock_held_by_a_run(record_store, key):
        assert record_store.lock_is_held(key) is True
        assert record_store.lock_is_held(key) is True

    assert record_store.lock_is_held(key) is False
    assert sorted(path.name for path in record_store.key_dir(key).iterdir()) == ["lock"]


def test_the_lock_probe_does_not_mistake_another_reader_for_a_run(record_store: RecordStore) -> None:
    key = "c" * 64
    record_store.ensure_key_dir(key)
    with record_store.lock_path(key).open("w") as reader:
        fcntl.flock(reader.fileno(), fcntl.LOCK_SH)

        assert record_store.lock_is_held(key) is False


def test_a_waiting_run_gets_the_lock_at_once_after_a_probe(record_store: RecordStore) -> None:
    key = "d" * 64
    record_store.ensure_key_dir(key)
    record_store.lock_path(key).touch()
    record_store.lock_is_held(key)

    with acquire_flock(record_store.lock_path(key), 0, 0.02, "the probe left the lock held"):
        pass


def check_the_lookup_gives_up_quietly(
    found: dict[str, object], capsys: pytest.CaptureFixture[str], tmp_path: Path, *, error: str, digest: str | None
) -> None:
    assert list(found) == [*OBJECT_KEYS, "error"]
    assert found == {
        "tier": "full",
        "status": "none",
        "key": None if digest is None else digest[:12],
        "cached": None,
        "duration_seconds": None,
        "log": None,
        "request": REQUEST_TEXT,
        "error": error,
    }
    assert str(tmp_path) not in json.dumps(found)
    assert capsys.readouterr() == ("", "")


def test_an_index_with_unmerged_paths_gives_none_and_the_code_state_phrase(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    request = make_request(tmp_repo_dir, [sh("true")])
    unmerge_a_path(tmp_repo_dir)

    found = look_up(request, record_store, tmp_path)

    check_the_lookup_gives_up_quietly(found, capsys, tmp_path, error=CODE_STATE_ERROR, digest=None)
    assert "conflicted.txt" not in json.dumps(found)


def test_a_key_file_that_is_not_a_file_gives_none_and_the_code_state_phrase(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_repo_dir / "uv.lock").mkdir()
    request = make_request(tmp_repo_dir, [sh("true")], key_files=("uv.lock",))

    found = look_up(request, record_store, tmp_path)

    check_the_lookup_gives_up_quietly(found, capsys, tmp_path, error=CODE_STATE_ERROR, digest=None)
    assert "uv.lock" not in json.dumps(found)


def test_a_checkout_that_is_not_a_repository_gives_none_and_the_code_state_phrase(
    tmp_path: Path, record_store: RecordStore, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "plain").mkdir()
    request = make_request(tmp_path / "plain", [sh("true")])

    found = look_up(request, record_store, tmp_path)

    check_the_lookup_gives_up_quietly(found, capsys, tmp_path, error=CODE_STATE_ERROR, digest=None)


def test_an_os_error_while_the_state_is_computed_gives_none_and_the_code_state_phrase_without_its_text(
    tmp_repo_dir: Path,
    record_store: RecordStore,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = make_request(tmp_repo_dir, [sh("true")])

    def fail(_: VerificationRequest) -> None:
        raise OSError("the device said that /private/place is gone")

    monkeypatch.setattr(lookup, "keyed_state", fail)

    found = look_up(request, record_store, tmp_path)

    check_the_lookup_gives_up_quietly(found, capsys, tmp_path, error=CODE_STATE_ERROR, digest=None)
    assert "private" not in json.dumps(found)


@pytest.mark.parametrize(
    "text",
    ["{not json", json.dumps({"a": "record of another shape"}), "[]", "[" * 200_000],
    ids=["not-json", "foreign-fields", "not-an-object", "nested-deeper-than-the-interpreter-allows"],
)
def test_a_corrupt_record_gives_none_and_the_record_phrase(
    tmp_repo_dir: Path,
    record_store: RecordStore,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    text: str,
) -> None:
    request = make_request(tmp_repo_dir, [sh("true")])
    digest = digest_of(request)
    record_store.ensure_key_dir(digest)
    (record_store.key_dir(digest) / "0001.json").write_text(text, encoding="utf-8")

    found = look_up(request, record_store, tmp_path)

    check_the_lookup_gives_up_quietly(found, capsys, tmp_path, error=RECORD_ERROR, digest=digest)
    assert "0001.json" not in json.dumps(found)
    assert "another shape" not in json.dumps(found)


def test_a_record_whose_numbers_are_forged_gives_none_and_never_quotes_the_forgery(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    request = make_request(tmp_repo_dir, [sh("true")])
    forge(record_store, request, 1, "pass")
    digest = digest_of(request)
    path = record_store.key_dir(digest) / "0001.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    path.chmod(0o644)
    path.write_text(json.dumps({**document, "tier": "full\n- [agent/orchestrator] a forged line"}), encoding="utf-8")

    found = look_up(request, record_store, tmp_path)

    check_the_lookup_gives_up_quietly(found, capsys, tmp_path, error=RECORD_ERROR, digest=digest)
    assert "forged" not in json.dumps(found)


def test_a_lock_that_cannot_be_opened_gives_none_and_the_record_phrase(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    request = make_request(tmp_repo_dir, [sh("true")])
    digest = digest_of(request)
    record_store.ensure_key_dir(digest)
    record_store.lock_path(digest).symlink_to("lock")

    found = look_up(request, record_store, tmp_path)

    check_the_lookup_gives_up_quietly(found, capsys, tmp_path, error=RECORD_ERROR, digest=digest)


def test_every_status_object_has_the_same_keys_in_the_same_order(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path
) -> None:
    request = make_request(tmp_repo_dir, [sh("true")])
    seen = [list(look_up(request, record_store, tmp_path))]
    forge(record_store, request, 1, "aborted")
    seen.append(list(look_up(request, record_store, tmp_path)))
    forge(record_store, request, 2, "pass")
    seen.append(list(look_up(request, record_store, tmp_path)))

    assert seen == [OBJECT_KEYS] * 3


def test_a_fast_pass_of_the_state_is_not_a_record_of_the_full_tier_and_the_lookup_of_the_full_tier_says_none(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    fast = make_request(tmp_repo_dir, [count_to(counter)], tier="fast")
    full = make_request(tmp_repo_dir, [count_to(counter)])
    ran = ensure_record(fast, record_store)
    assert ran.stored is not None
    assert (ran.stored.record.tier, ran.stored.record.result) == ("fast", "pass")
    assert executions(counter) == 1
    before = sorted(path.name for path in (tmp_path / "records").iterdir())

    found = look_up(full, record_store, tmp_path)

    assert (found["tier"], found["status"], found["key"]) == ("full", "none", digest_of(full)[:12])
    assert digest_of(full) != ran.key
    assert (found["cached"], found["duration_seconds"], found["log"]) == (None, None, None)
    assert executions(counter) == 1
    assert sorted(path.name for path in (tmp_path / "records").iterdir()) == before
    assert not record_store.key_dir(digest_of(full)).exists()


def test_the_request_is_built_from_the_unit_of_the_request_and_not_from_a_record(
    tmp_repo_dir: Path, record_store: RecordStore, tmp_path: Path
) -> None:
    request = make_request(tmp_repo_dir, [sh("true")])
    forge(record_store, request, 1, "pass")
    other = dataclasses.replace(request, unit_id="EX-F1-S1-T2")

    assert look_up(request, record_store, tmp_path)["request"] == REQUEST_TEXT
    assert look_up(other, record_store, tmp_path)["request"] == "uv run devbench run-tests EX-F1-S1-T2"
