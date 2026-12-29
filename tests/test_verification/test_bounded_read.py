"""The two members that the figures, the listing and the warning read the store with: ``keys`` and a bounded read.

A key directory can hold anything a user of the machine put there. The bounded read opens a record file once, without
blocking and without following a link, and refuses what is not a regular file or is larger than the cap, so a pipe, a
link to an endless device or a huge file never hangs or exhausts a reader. Every test of a hostile file runs inside
``bounded()``, which fails the test instead of hanging the run.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path

import pytest
from test_verification.conftest import (
    bounded,
    key_of,
    make_a_directory,
    make_a_link_to_an_endless_device,
    make_a_pipe,
    make_record,
)

from devbench.constants import VERIFICATION_RECORD_READ_MAX_BYTES
from devbench.verification.store import RecordStore, VerificationStoreError

KEY = key_of("a")
OTHER_KEY = key_of("b")


def make_a_link_to_a_record(path: Path) -> None:
    """A link to a regular file that holds a valid record of the key of ``path``'s directory."""
    target = path.parent.parent / "target-record.json"
    target.write_text(json.dumps(make_record(key=path.parent.name).to_document()), encoding="utf-8")
    path.symlink_to(target)


def make_a_record_one_byte_over_the_cap(path: Path) -> None:
    text = json.dumps(make_record(key=path.parent.name).to_document())
    path.write_text(text + " " * (VERIFICATION_RECORD_READ_MAX_BYTES + 1 - len(text)), encoding="utf-8")


def hostile_record_path(store: RecordStore, make: Callable[[Path], None]) -> Path:
    path = store.key_dir(KEY) / "0001.json"
    path.parent.mkdir(parents=True)
    make(path)
    return path


HOSTILE_RECORD_FILES: dict[str, tuple[Callable[[Path], None], str]] = {
    "a-pipe": (make_a_pipe, "is not a regular file"),
    "a-link-to-a-regular-file": (make_a_link_to_a_record, "could not be opened as a record file"),
    "a-link-to-an-endless-device": (make_a_link_to_an_endless_device, "could not be opened as a record file"),
    "a-directory-named-like-a-record": (make_a_directory, "is not a regular file"),
    "a-file-over-the-cap": (make_a_record_one_byte_over_the_cap, "is larger than"),
}


def test_keys_are_the_directories_named_by_64_lower_case_hex_digits_and_nothing_else(record_store: RecordStore) -> None:
    root = record_store.key_dir(KEY).parent
    root.mkdir(parents=True)
    for name in (KEY, OTHER_KEY, key_of("A"), key_of("c")[:-1], key_of("d") + "0", "not-a-key", "canary.json.dir"):
        (root / name).mkdir()
    (root / "canary.json").write_text("{}", encoding="utf-8")
    (root / "canary.lock").write_text("", encoding="utf-8")
    (root / "canary.json.tmp").write_text("{}", encoding="utf-8")
    (root / "stray.txt").write_text("x", encoding="utf-8")
    (root / key_of("e")).write_text("a file named like a key", encoding="utf-8")
    (root / key_of("f")).symlink_to(root / KEY, target_is_directory=True)

    with bounded():
        found = record_store.keys()

    assert found == [KEY, OTHER_KEY]
    assert (root / key_of("f")).is_dir()


def test_keys_of_a_records_directory_that_does_not_exist_is_empty(record_store: RecordStore) -> None:
    assert record_store.keys() == []


def test_keys_of_a_records_path_that_is_a_file_raises_and_creates_nothing(record_store: RecordStore) -> None:
    root = record_store.key_dir(KEY).parent
    root.parent.mkdir(parents=True, exist_ok=True)
    root.write_text("not a directory", encoding="utf-8")

    with pytest.raises(OSError, match="Not a directory"):
        record_store.keys()

    assert root.read_text(encoding="utf-8") == "not a directory"


def test_a_bounded_read_gives_what_the_plain_read_gives(record_store: RecordStore) -> None:
    record_store.write(KEY, 1, make_record(key=KEY, sequence=1))
    record_store.write(KEY, 2, make_record(key=KEY, sequence=2, result="fail"))
    record_store.write(KEY, 3, make_record(key=KEY, sequence=3, result="aborted"))

    assert record_store.read_all(KEY, bounded=True) == record_store.read_all(KEY)
    assert [stored.sequence for stored in record_store.read_all(KEY, bounded=True)] == [1, 2, 3]
    assert record_store.read_all(OTHER_KEY, bounded=True) == []


@pytest.mark.parametrize("name", HOSTILE_RECORD_FILES)
def test_a_bounded_read_refuses_a_hostile_record_file_at_once(record_store: RecordStore, name: str) -> None:
    make, words = HOSTILE_RECORD_FILES[name]
    path = hostile_record_path(record_store, make)

    with bounded(), pytest.raises(VerificationStoreError, match=rf"{path.name} {words}"):
        record_store.read_all(KEY, bounded=True)


@pytest.mark.parametrize("name", HOSTILE_RECORD_FILES)
def test_a_refused_file_leaves_no_descriptor_open(record_store: RecordStore, name: str) -> None:
    refusals, slack = 20, 5  # a leak costs one descriptor per refusal; the slack is for unrelated noise in the worker
    hostile_record_path(record_store, HOSTILE_RECORD_FILES[name][0])
    before = len(list(Path("/dev/fd").iterdir()))

    with bounded():
        for _ in range(refusals):
            with pytest.raises(VerificationStoreError):
                record_store.read_all(KEY, bounded=True)

    assert len(list(Path("/dev/fd").iterdir())) <= before + slack


def test_a_pipe_that_a_writer_holds_open_is_refused_as_not_a_regular_file_and_not_read(
    record_store: RecordStore,
) -> None:
    path = hostile_record_path(record_store, make_a_pipe)
    writer = os.open(path, os.O_RDWR | os.O_NONBLOCK)  # a reader and a writer at once: opening it never blocks
    try:
        with bounded(), pytest.raises(VerificationStoreError, match=rf"{path.name} is not a regular file"):
            record_store.read_all(KEY, bounded=True)
    finally:
        os.close(writer)


def test_a_record_of_exactly_the_cap_is_read_and_one_byte_more_is_not(record_store: RecordStore) -> None:
    written = record_store.write(KEY, 1, make_record(key=KEY))
    path = record_store.key_dir(KEY) / "0001.json"
    text = path.read_text(encoding="utf-8").rstrip("\n")
    path.chmod(0o644)

    path.write_text(text + " " * (VERIFICATION_RECORD_READ_MAX_BYTES - len(text)), encoding="utf-8")
    assert path.stat().st_size == VERIFICATION_RECORD_READ_MAX_BYTES
    assert record_store.read_all(KEY, bounded=True) == [written]

    path.write_text(text + " " * (VERIFICATION_RECORD_READ_MAX_BYTES + 1 - len(text)), encoding="utf-8")
    with pytest.raises(VerificationStoreError, match="larger than"):
        record_store.read_all(KEY, bounded=True)


def test_the_plain_read_has_no_cap_and_is_what_a_read_is_without_the_keyword(record_store: RecordStore) -> None:
    written = record_store.write(KEY, 1, make_record(key=KEY))
    path = record_store.key_dir(KEY) / "0001.json"
    text = path.read_text(encoding="utf-8").rstrip("\n")
    path.chmod(0o644)
    path.write_text(text + " " * (VERIFICATION_RECORD_READ_MAX_BYTES + 1 - len(text)), encoding="utf-8")

    assert record_store.read_all(KEY) == [written]
    assert record_store.read_all(KEY, bounded=False) == [written]


def test_a_bounded_read_of_a_record_that_is_not_json_names_the_file(record_store: RecordStore) -> None:
    directory = record_store.key_dir(KEY)
    directory.mkdir(parents=True)
    (directory / "0001.json").write_bytes(b"\xff\xfe not json")

    with pytest.raises(VerificationStoreError, match=r"0001\.json could not be read as JSON"):
        record_store.read_all(KEY, bounded=True)
