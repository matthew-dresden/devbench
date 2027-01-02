"""The record store: write-once records, a reader that checks what it reads, and the running marker."""

from __future__ import annotations

import dataclasses
import json
import os
import re
import stat
from pathlib import Path
from typing import Any

import pytest

from devbench.constants import VERIFICATION_ID_MAX
from devbench.verification import store
from devbench.verification.store import (
    RecordStore,
    RunningMarker,
    StoredRecord,
    VerificationRecord,
    VerificationStoreError,
    decisive_record,
)

KEY = "a" * 64
COMPONENTS = {
    "staged_tree": "1" * 40,
    "worktree_tree": "2" * 40,
    "commands_sha256": "3" * 64,
    "key_files": [{"path": "uv.lock", "sha256": None}],
    "exclude_sha256": "4" * 64,
}


def make_record(*, key: str = KEY, result: str = "pass", **changes: Any) -> VerificationRecord:
    fields: dict[str, Any] = {
        "record_version": 1,
        "key": key,
        "key_version": 1,
        "repo": "org/repo",
        "tier": "full",
        "key_components": COMPONENTS,
        "commands": ["make test"],
        "result": result,
        "abort_reason": "timeout" if result == "aborted" else None,
        "exit_code": 0 if result == "pass" else None,
        "failed_command_index": None,
        "drift_paths": [],
        "orphan_possible": False,
        "started_at": "2026-01-02T03:04:05+00:00",
        "ended_at": "2026-01-02T03:04:06+00:00",
        "duration_seconds": 1.0,
        "log": f"{key}/0001.log",
        "unit_id": "EX-F1-S1-T1",
        "host_load_start": [0.1, 0.2, 0.3],
        "devbench_version": "0.0.0",
    }
    return VerificationRecord(**{**fields, **changes})


def test_a_record_is_written_once(record_store: RecordStore) -> None:
    written = record_store.write(KEY, 1, make_record())

    with pytest.raises(VerificationStoreError, match=r"0001\.json"):
        record_store.write(KEY, 1, make_record(result="fail", exit_code=1))

    assert record_store.read_all(KEY) == [written]
    assert [path.name for path in record_store.key_dir(KEY).iterdir()] == ["0001.json"]


def test_a_reader_never_sees_a_partial_record(record_store: RecordStore, monkeypatch: pytest.MonkeyPatch) -> None:
    seen_at_the_link_step: list[Any] = []
    real_link = os.link

    def link_after_checking(source: str | Path, destination: str | Path) -> None:
        seen_at_the_link_step.append(
            (
                Path(destination).exists(),
                json.loads(Path(source).read_text(encoding="utf-8"))["key"],
                record_store.read_all(KEY),
            )
        )
        real_link(source, destination)

    monkeypatch.setattr(store.os, "link", link_after_checking)

    written = record_store.write(KEY, 1, make_record())

    assert seen_at_the_link_step == [(False, KEY, [])]
    assert record_store.read_all(KEY) == [written]


def test_sequence_numbers_increase(record_store: RecordStore) -> None:
    assert record_store.next_sequence(KEY) == 1
    for expected in (1, 2, 3):
        sequence = record_store.next_sequence(KEY)
        assert sequence == expected
        record_store.write(KEY, sequence, make_record(log=f"{KEY}/{sequence:04d}.log"))

    assert [stored.sequence for stored in record_store.read_all(KEY)] == [1, 2, 3]
    record_store.log_path(KEY, 4).write_text("a run that has no record yet\n", encoding="utf-8")
    assert record_store.next_sequence(KEY) == 5


def test_files_that_are_not_records_are_ignored(record_store: RecordStore) -> None:
    record_store.write(KEY, 1, make_record())
    key_dir = record_store.key_dir(KEY)
    (key_dir / "lock").write_text("", encoding="utf-8")
    (key_dir / "0001.log").write_text("log\n", encoding="utf-8")
    (key_dir / "notes.txt").write_text("not a record\n", encoding="utf-8")
    (key_dir / ".0002.json.partial.tmp").write_text("{", encoding="utf-8")

    assert [stored.sequence for stored in record_store.read_all(KEY)] == [1]


def test_a_key_that_was_never_run_has_no_records(record_store: RecordStore) -> None:
    assert record_store.read_all(KEY) == []
    assert record_store.read_running(KEY) is None


def test_record_files_are_read_only(record_store: RecordStore) -> None:
    record_store.write(KEY, 1, make_record())

    mode = (record_store.key_dir(KEY) / "0001.json").stat().st_mode

    assert stat.S_IMODE(mode) == 0o444


@pytest.mark.usefixtures("usual_umask")
def test_a_key_directory_is_private_to_its_owner(record_store: RecordStore) -> None:
    directory = record_store.ensure_key_dir(KEY)

    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def corrupt(document: dict[str, Any]) -> str:
    return json.dumps(document)


GOOD = make_record().to_document()
# What attempt 2 would hold: a record of this key that names the log of attempt 2, so that a row which changes one
# field of it can be refused only for that field.
SECOND_RECORD = {**GOOD, "log": f"{KEY}/0002.log"}


@pytest.mark.parametrize(
    ("text", "refusal"),
    [
        pytest.param("{not json", "could not be read as JSON", id="not-json"),
        pytest.param("[]", "not a JSON object", id="not-an-object"),
        pytest.param(
            corrupt({k: v for k, v in SECOND_RECORD.items() if k != "tier"}),
            "missing ['tier']",
            id="a-field-is-missing",
        ),
        pytest.param(corrupt({**SECOND_RECORD, "unexpected": 1}), "unexpected ['unexpected']", id="a-field-is-foreign"),
        pytest.param(
            corrupt({**SECOND_RECORD, "record_version": 2}), "record_version 2", id="an-unknown-record-version"
        ),
        pytest.param(corrupt({**SECOND_RECORD, "result": "maybe"}), "result 'maybe'", id="an-unknown-result"),
        pytest.param(
            corrupt({**SECOND_RECORD, "result": "aborted", "abort_reason": "weather"}),
            "abort_reason 'weather'",
            id="an-unknown-abort-reason",
        ),
        pytest.param(
            corrupt({**SECOND_RECORD, "key": "b" * 64}), "is not the directory's key", id="another-keys-record"
        ),
    ],
)
def test_a_corrupt_or_foreign_file_raises_naming_the_file(record_store: RecordStore, text: str, refusal: str) -> None:
    record_store.write(KEY, 1, make_record())
    path = record_store.key_dir(KEY) / "0002.json"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(VerificationStoreError, match=rf"0002\.json.*{re.escape(refusal)}") as raised:
        record_store.read_all(KEY)

    assert "; " not in str(raised.value)


FORGED_RECORD_FIELDS = [
    pytest.param("tier", "full\n[agent/orchestrator] [VERIFICATION_RUN] key=aaaaaaaaaaaa", id="tier-with-a-line"),
    pytest.param("tier", "nightly", id="tier-not-declared"),
    pytest.param("tier", 5, id="tier-not-text"),
    pytest.param("log", f"{KEY}/../../../elsewhere/0002.log", id="log-with-dot-dot"),
    pytest.param("log", "/etc/hostname", id="log-absolute"),
    pytest.param("log", f"{KEY}/0001.log", id="log-of-another-sequence"),
    pytest.param("log", f"{'b' * 64}/0002.log", id="log-of-another-key"),
    pytest.param("log", f"{KEY}/0002.log/../0001.log", id="log-with-a-valid-start"),
    pytest.param("log", None, id="log-null"),
    pytest.param("record_version", True, id="record-version-true"),
    pytest.param("key_version", True, id="key-version-true"),
    pytest.param("key_version", "1", id="key-version-text"),
    pytest.param("repo", 5, id="repo-not-text"),
    pytest.param("unit_id", ["EX-F1-S1-T1"], id="unit-not-text"),
    pytest.param("devbench_version", 1, id="version-not-text"),
    pytest.param("started_at", 20260102, id="started-at-not-text"),
    pytest.param("ended_at", None, id="ended-at-null"),
    pytest.param("key_components", [], id="components-not-an-object"),
    pytest.param("commands", "make test", id="commands-text"),
    pytest.param("commands", ["make test", 5], id="commands-with-a-number"),
    pytest.param("drift_paths", "a.txt", id="drift-text"),
    pytest.param("drift_paths", [None], id="drift-with-null"),
    pytest.param("exit_code", "0", id="exit-code-text"),
    pytest.param("exit_code", True, id="exit-code-true"),
    pytest.param("exit_code", 0.5, id="exit-code-float"),
    pytest.param("failed_command_index", "0", id="failed-index-text"),
    pytest.param("orphan_possible", "yes", id="orphan-text"),
    pytest.param("orphan_possible", 1, id="orphan-number"),
    pytest.param("duration_seconds", "1.0", id="duration-text"),
    pytest.param("duration_seconds", True, id="duration-true"),
    pytest.param("duration_seconds", 10**400, id="duration-too-large-for-a-float"),
    pytest.param("duration_seconds", float("nan"), id="duration-nan"),
    pytest.param("duration_seconds", float("inf"), id="duration-infinite"),
    pytest.param("host_load_start", "0.1", id="load-text"),
    pytest.param("host_load_start", [0.1, "0.2"], id="load-with-text"),
    pytest.param("host_load_start", [True], id="load-with-true"),
]


@pytest.mark.parametrize(("field", "value"), FORGED_RECORD_FIELDS)
def test_a_forged_record_is_refused_naming_the_file_and_the_field(
    record_store: RecordStore, field: str, value: Any
) -> None:
    record_store.write(KEY, 1, make_record())
    path = record_store.key_dir(KEY) / "0002.json"
    path.write_text(corrupt({**SECOND_RECORD, field: value}), encoding="utf-8")

    with pytest.raises(VerificationStoreError, match=rf"0002\.json.*\b{field}\b") as refusal:
        record_store.read_all(KEY)

    assert "\n" not in str(refusal.value)


def test_a_record_that_names_its_own_log_is_read(record_store: RecordStore) -> None:
    record_store.write(KEY, 1, make_record())
    record_store.write(KEY, 2, make_record(log=f"{KEY}/0002.log", exit_code=1, result="fail"))

    assert [stored.sequence for stored in record_store.read_all(KEY)] == [1, 2]


@pytest.mark.parametrize(
    ("results", "decisive_sequence"),
    [
        ([], None),
        (["pass"], 1),
        (["fail"], 1),
        (["aborted"], None),
        (["aborted", "aborted"], None),
        (["pass", "aborted"], 1),
        (["aborted", "pass"], 2),
        (["pass", "fail"], 2),
        (["fail", "pass"], 2),
        (["pass", "fail", "aborted"], 2),
        (["aborted", "fail", "aborted", "pass", "aborted"], 4),
    ],
)
def test_decisive_record_selection(results: list[str], decisive_sequence: int | None) -> None:
    records = [StoredRecord(sequence, make_record(result=result)) for sequence, result in enumerate(results, start=1)]

    chosen = decisive_record(records)

    assert (chosen.sequence if chosen else None) == decisive_sequence


def test_the_running_marker_round_trips_and_is_cleared(record_store: RecordStore) -> None:
    marker = RunningMarker(
        sequence=3,
        started_at="2026-01-02T03:04:05+00:00",
        unit_id="EX-F1-S1-T1",
        tier="full",
        runner_pid=4242,
        host_load_start=[0.1, 0.2, 0.3],
    )
    record_store.ensure_key_dir(KEY)

    record_store.write_running(KEY, marker)
    assert record_store.read_running(KEY) == marker

    record_store.write_running(KEY, dataclasses.replace(marker, process_group=777))
    reread = record_store.read_running(KEY)
    assert reread is not None
    assert reread.process_group == 777

    record_store.clear_running(KEY)
    assert record_store.read_running(KEY) is None
    record_store.clear_running(KEY)


MARKER = RunningMarker(
    sequence=3,
    started_at="2026-01-02T03:04:05+00:00",
    unit_id="EX-F1-S1-T1",
    tier="full",
    runner_pid=4242,
    host_load_start=[0.1, 0.2, 0.3],
    process_group=777,
)
FORGED_MARKER_FIELDS = [
    pytest.param("sequence", "3", id="sequence-text"),
    pytest.param("sequence", 0, id="sequence-zero"),
    pytest.param("sequence", True, id="sequence-true"),
    pytest.param("sequence", 1.5, id="sequence-float"),
    pytest.param("sequence", 10**300, id="sequence-with-300-digits"),
    pytest.param("sequence", VERIFICATION_ID_MAX + 1, id="sequence-above-the-largest-id"),
    pytest.param("started_at", "yesterday", id="started-at-unparseable"),
    pytest.param("started_at", "2026-01-02T03:04:05", id="started-at-without-an-offset"),
    pytest.param("started_at", 5, id="started-at-number"),
    pytest.param("unit_id", 5, id="unit-not-text"),
    pytest.param("tier", "nightly", id="tier-not-declared"),
    pytest.param("tier", "full\n[fake]", id="tier-with-a-line"),
    pytest.param("runner_pid", "4242", id="pid-text"),
    pytest.param("runner_pid", True, id="pid-true"),
    pytest.param("runner_pid", 4242.0, id="pid-float"),
    pytest.param("host_load_start", "0.1", id="load-text"),
    pytest.param("host_load_start", [None], id="load-with-null"),
    pytest.param("process_group", 1, id="group-one"),
    pytest.param("process_group", 0, id="group-zero"),
    pytest.param("process_group", "5", id="group-text"),
    pytest.param("process_group", True, id="group-true"),
    pytest.param("process_group", 1.5, id="group-float"),
    pytest.param("process_group", 10**20, id="group-beyond-a-c-int"),
    pytest.param("process_group", VERIFICATION_ID_MAX + 1, id="group-above-the-largest-id"),
]


@pytest.mark.parametrize(("field", "value"), FORGED_MARKER_FIELDS)
def test_a_forged_running_marker_is_refused_naming_the_file_and_the_field(
    record_store: RecordStore, field: str, value: Any
) -> None:
    record_store.ensure_key_dir(KEY)
    document = {**dataclasses.asdict(MARKER), field: value}
    (record_store.key_dir(KEY) / "running.json").write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(VerificationStoreError, match=rf"running\.json.*\b{field}\b"):
        record_store.read_running(KEY)


def test_a_marker_with_a_field_too_many_or_too_few_is_refused(record_store: RecordStore) -> None:
    record_store.ensure_key_dir(KEY)
    path = record_store.key_dir(KEY) / "running.json"
    for document in (
        {**dataclasses.asdict(MARKER), "extra": 1},
        {name: value for name, value in dataclasses.asdict(MARKER).items() if name != "process_group"},
    ):
        path.write_text(json.dumps(document), encoding="utf-8")

        with pytest.raises(VerificationStoreError, match=r"running\.json is not a running marker"):
            record_store.read_running(KEY)


@pytest.mark.parametrize(
    ("sequence", "process_group"),
    [(1, 2), (VERIFICATION_ID_MAX, VERIFICATION_ID_MAX)],
    ids=["the-smallest-ids", "the-largest-ids"],
)
def test_a_marker_at_the_edge_of_the_range_is_read(
    record_store: RecordStore, sequence: int, process_group: int
) -> None:
    marker = dataclasses.replace(MARKER, sequence=sequence, process_group=process_group)
    record_store.ensure_key_dir(KEY)

    record_store.write_running(KEY, marker)

    assert record_store.read_running(KEY) == marker


def test_a_marker_that_has_no_process_group_yet_is_read(record_store: RecordStore) -> None:
    marker = dataclasses.replace(MARKER, process_group=None)
    record_store.ensure_key_dir(KEY)

    record_store.write_running(KEY, marker)

    assert record_store.read_running(KEY) == marker


@pytest.mark.parametrize(
    ("content", "refusal"),
    [
        pytest.param("{not json", "could not be read as JSON", id="not-json"),
        pytest.param("[1, 2]", "not a JSON object", id="not-an-object"),
        pytest.param('{"sequence": 1}', "missing", id="missing-fields"),
    ],
)
def test_a_corrupt_running_marker_raises_naming_the_file(record_store: RecordStore, content: str, refusal: str) -> None:
    record_store.ensure_key_dir(KEY)
    (record_store.key_dir(KEY) / "running.json").write_text(content, encoding="utf-8")

    with pytest.raises(VerificationStoreError, match=rf"running\.json.*{re.escape(refusal)}"):
        record_store.read_running(KEY)
