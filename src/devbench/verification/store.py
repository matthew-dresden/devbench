"""The record store: one directory per key, holding the records of every attempt to verify that code state.

Layout, under ``<workspace>/.devbench/verification-records/<key>/``: ``lock`` (the flock file), ``running.json`` (only
while a run is live), and for each attempt ``NNNN.json`` (the record) and ``NNNN.log`` (what the commands printed).

A record is written once: to a temporary name in the same directory, then linked to its final name, which fails if the
name is taken. A reader therefore sees either no record or a whole one, and devbench never rewrites or deletes one.
A reader checks everything it reads and raises, naming the file, rather than skipping a record or a marker it does not
understand.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import stat
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from pathlib import Path
from typing import Any, TypeGuard

from devbench.constants import (
    VERIFICATION_ABORT_REASONS,
    VERIFICATION_DIRECTORY_MODE,
    VERIFICATION_ID_MAX,
    VERIFICATION_LOCK_FILE_NAME,
    VERIFICATION_LOG_SUFFIX,
    VERIFICATION_RECORD_FILE_MODE,
    VERIFICATION_RECORD_READ_MAX_BYTES,
    VERIFICATION_RECORD_SUFFIX,
    VERIFICATION_RECORD_VERSION,
    VERIFICATION_RESULT_ABORTED,
    VERIFICATION_RESULTS,
    VERIFICATION_RUNNING_FILE_NAME,
    VERIFICATION_SEQUENCE_WIDTH,
    VERIFICATION_TIERS,
)

_SEQUENCE = rf"(\d{{{VERIFICATION_SEQUENCE_WIDTH},}})"
_RECORD_NAME = re.compile(_SEQUENCE + re.escape(VERIFICATION_RECORD_SUFFIX))
_ATTEMPT_NAME = re.compile(
    _SEQUENCE + "(?:" + re.escape(VERIFICATION_RECORD_SUFFIX) + "|" + re.escape(VERIFICATION_LOG_SUFFIX) + ")"
)
_TEMPORARY_PREFIX = ".record-"
_TEMPORARY_SUFFIX = ".tmp"
_KEY_DIRECTORY_NAME = re.compile(r"[0-9a-f]{64}")


def _is_text(value: object) -> bool:
    return isinstance(value, str)


def _is_int(value: object) -> TypeGuard[int]:
    """An integer; a boolean is not one, although Python says it is."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _is_finite_number(value: object) -> bool:
    """A finite number: NaN, infinity and an integer too large for a float are not."""
    if not isinstance(value, int | float) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _is_bool(value: object) -> bool:
    return isinstance(value, bool)


def _is_int_or_null(value: object) -> bool:
    return value is None or _is_int(value)


def _is_object(value: object) -> bool:
    return isinstance(value, dict)


def _is_list_of_text(value: object) -> bool:
    return isinstance(value, list) and all(_is_text(item) for item in value)


def _is_list_of_numbers(value: object) -> bool:
    return isinstance(value, list) and all(_is_number(item) for item in value)


def _is_group_id(value: object) -> bool:
    """``None``, or a process group a run could have made: an integer from 2 up to the largest the system accepts.

    0 and 1 name no group a run could have made.
    """
    return value is None or (_is_int(value) and 2 <= value <= VERIFICATION_ID_MAX)


def _is_time_with_offset(value: object) -> bool:
    """An ISO 8601 time that names its UTC offset, because a reader subtracts it from a time that has one."""
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).utcoffset() is not None
    except ValueError:
        return False


# Every field that is checked by its kind alone: the check and what it asks for, as the refusal words it.
_RECORD_KINDS: dict[str, tuple[Callable[[object], bool], str]] = {
    "key_version": (_is_int, "an integer"),
    "repo": (_is_text, "a string"),
    "unit_id": (_is_text, "a string"),
    "devbench_version": (_is_text, "a string"),
    "started_at": (_is_text, "a string"),
    "ended_at": (_is_text, "a string"),
    "key_components": (_is_object, "an object"),
    "commands": (_is_list_of_text, "a list of strings"),
    "drift_paths": (_is_list_of_text, "a list of strings"),
    "exit_code": (_is_int_or_null, "an integer or null"),
    "failed_command_index": (_is_int_or_null, "an integer or null"),
    "orphan_possible": (_is_bool, "a boolean"),
    "duration_seconds": (_is_finite_number, "a finite number"),
    "host_load_start": (_is_list_of_numbers, "a list of numbers"),
}
_MARKER_KINDS: dict[str, tuple[Callable[[object], bool], str]] = {
    "started_at": (_is_time_with_offset, "an ISO 8601 time with a UTC offset"),
    "unit_id": (_is_text, "a string"),
    "runner_pid": (_is_int, "an integer"),
    "host_load_start": (_is_list_of_numbers, "a list of numbers"),
    "process_group": (_is_group_id, f"null or an integer from 2 to {VERIFICATION_ID_MAX}"),
}


def _problems_of_kind(document: dict[str, Any], kinds: dict[str, tuple[Callable[[object], bool], str]]) -> list[str]:
    return [
        f"{name} {document[name]!r} is not {description}"
        for name, (accepts, description) in kinds.items()
        if not accepts(document[name])
    ]


class VerificationStoreError(RuntimeError):
    """A file in the store is corrupt or foreign, or a record could not be written."""


# What reading a file or a line that a user of the machine can write may raise in a reader that must never end in a
# traceback: a refused file or a file system error, text that is not JSON or not UTF-8, JSON nested deeper than the
# interpreter reads, and a time or a number that no date or float can hold.
UNTRUSTED_CONTENT_ERRORS: tuple[type[Exception], ...] = (
    OSError,
    ValueError,
    OverflowError,
    RecursionError,
    VerificationStoreError,
)


@dataclass(frozen=True)
class VerificationRecord:
    """The outcome of one attempt to verify one code state; its fields are the keys of the record file."""

    record_version: int
    key: str
    key_version: int
    repo: str
    tier: str
    key_components: dict[str, Any]
    commands: list[str]
    result: str
    abort_reason: str | None
    exit_code: int | None
    failed_command_index: int | None
    drift_paths: list[str]
    orphan_possible: bool
    started_at: str
    ended_at: str
    duration_seconds: float
    log: str
    unit_id: str
    host_load_start: list[float]
    devbench_version: str

    def to_document(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_document(cls, document: object, *, source: Path, key: str, log: str) -> VerificationRecord:
        """Read a record that ``source`` holds, which must be one of ``key``'s and name ``log`` as its log.

        Raises:
            VerificationStoreError: ``document`` is not a record of this version for this key, or a field is of the
                wrong kind.
        """
        if not isinstance(document, dict):
            raise VerificationStoreError(f"{source} is not a verification record: it is not a JSON object.")
        expected = {field.name for field in fields(cls)}
        if set(document) != expected:
            raise VerificationStoreError(
                f"{source} is not a verification record: missing {sorted(expected - set(document))}, "
                f"unexpected {sorted(set(document) - expected)}."
            )
        problems = []
        if not _is_int(document["record_version"]) or document["record_version"] != VERIFICATION_RECORD_VERSION:
            problems.append(f"record_version {document['record_version']!r} is not {VERIFICATION_RECORD_VERSION}")
        if document["key"] != key:
            problems.append(f"key {document['key']!r} is not the directory's key {key!r}")
        if document["tier"] not in VERIFICATION_TIERS:
            problems.append(f"tier {document['tier']!r} is not one of {list(VERIFICATION_TIERS)}")
        if document["result"] not in VERIFICATION_RESULTS:
            problems.append(f"result {document['result']!r} is not one of {list(VERIFICATION_RESULTS)}")
        if document["abort_reason"] is not None and document["abort_reason"] not in VERIFICATION_ABORT_REASONS:
            problems.append(
                f"abort_reason {document['abort_reason']!r} is not one of {list(VERIFICATION_ABORT_REASONS)}"
            )
        if document["log"] != log:
            problems.append(f"log {document['log']!r} is not the log of this attempt, {log!r}")
        problems.extend(_problems_of_kind(document, _RECORD_KINDS))
        if problems:
            raise VerificationStoreError(f"{source} is not a valid verification record: {'; '.join(problems)}.")
        return cls(**document)


@dataclass(frozen=True)
class StoredRecord:
    """A record with the sequence number of its attempt, which is in its file name."""

    sequence: int
    record: VerificationRecord


@dataclass(frozen=True)
class RunningMarker:
    """What a live run leaves in ``running.json`` so that the next caller can tell the run died."""

    sequence: int
    started_at: str
    unit_id: str
    tier: str
    runner_pid: int
    host_load_start: list[float]
    process_group: int | None = None

    @classmethod
    def from_document(cls, document: object, *, source: Path) -> RunningMarker:
        """Read the marker that ``source`` holds.

        Raises:
            VerificationStoreError: ``document`` is not a marker, or a field is of the wrong kind.
        """
        if not isinstance(document, dict):
            raise VerificationStoreError(f"{source} is not a running marker: it is not a JSON object.")
        expected = {field.name for field in fields(cls)}
        if set(document) != expected:
            raise VerificationStoreError(
                f"{source} is not a running marker: missing {sorted(expected - set(document))}, "
                f"unexpected {sorted(set(document) - expected)}."
            )
        problems = []
        if not _is_int(document["sequence"]) or not 1 <= document["sequence"] <= VERIFICATION_ID_MAX:
            problems.append(f"sequence {document['sequence']!r} is not an integer from 1 to {VERIFICATION_ID_MAX}")
        if document["tier"] not in VERIFICATION_TIERS:
            problems.append(f"tier {document['tier']!r} is not one of {list(VERIFICATION_TIERS)}")
        problems.extend(_problems_of_kind(document, _MARKER_KINDS))
        if problems:
            raise VerificationStoreError(f"{source} is not a valid running marker: {'; '.join(problems)}.")
        return cls(**document)


def read_bounded_text(path: Path) -> str:
    """The text of the regular file at ``path``, read at most ``VERIFICATION_RECORD_READ_MAX_BYTES`` long.

    The file is opened once, without blocking (a pipe with no writer is refused, not waited for) and without following
    a link, and what is open must be a regular file, so a device, a pipe or a directory is never read.

    Raises:
        VerificationStoreError: The file cannot be opened, is not a regular file or is larger than the cap.
        ValueError: The file is not UTF-8 text.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError as exc:
        raise VerificationStoreError(f"{path} could not be opened as a record file.") from exc
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise VerificationStoreError(f"{path} is not a regular file.")
    with os.fdopen(descriptor, "rb") as handle:
        data = handle.read(VERIFICATION_RECORD_READ_MAX_BYTES + 1)
    if len(data) > VERIFICATION_RECORD_READ_MAX_BYTES:
        raise VerificationStoreError(f"{path} is larger than {VERIFICATION_RECORD_READ_MAX_BYTES} bytes.")
    return data.decode("utf-8")


def decisive_record(records: Sequence[StoredRecord]) -> StoredRecord | None:
    """The newest record that passed or failed; an aborted record is never decisive and never overrides one."""
    for stored in reversed(records):
        if stored.record.result != VERIFICATION_RESULT_ABORTED:
            return stored
    return None


class RecordStore:
    """The records directory of a workspace."""

    def __init__(self, records_root: Path) -> None:
        self._root = records_root

    def key_dir(self, key: str) -> Path:
        return self._root / key

    def ensure_key_dir(self, key: str) -> Path:
        directory = self.key_dir(key)
        directory.mkdir(parents=True, exist_ok=True, mode=VERIFICATION_DIRECTORY_MODE)
        return directory

    def lock_path(self, key: str) -> Path:
        return self.key_dir(key) / VERIFICATION_LOCK_FILE_NAME

    def lock_is_held(self, key: str) -> bool:
        """Whether a run holds the lock of ``key`` now, found by reading and creating nothing.

        The lock file is opened for reading when it exists, a shared lock is tried without waiting, and the file is
        closed at once, which drops the lock. A run holds the lock exclusively, so the try fails exactly while a run
        is in flight; other readers do not fail it. A caller that is waiting for the lock may fail one attempt while
        this holds it, and takes it at its next poll. No lock file means that no run holds it.

        Raises:
            OSError: The lock file exists but cannot be opened or locked.
        """
        try:
            descriptor = os.open(self.lock_path(key), os.O_RDONLY)
        except FileNotFoundError:
            return False
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(descriptor)
        return False

    def log_path(self, key: str, sequence: int) -> Path:
        return self.key_dir(key) / f"{sequence:0{VERIFICATION_SEQUENCE_WIDTH}d}{VERIFICATION_LOG_SUFFIX}"

    def relative_log(self, key: str, sequence: int) -> str:
        """The log of an attempt as a path relative to the records directory, as a record stores it."""
        return self.log_path(key, sequence).relative_to(self._root).as_posix()

    def _record_path(self, key: str, sequence: int) -> Path:
        return self.key_dir(key) / f"{sequence:0{VERIFICATION_SEQUENCE_WIDTH}d}{VERIFICATION_RECORD_SUFFIX}"

    def next_sequence(self, key: str) -> int:
        """One more than the highest attempt that has a record or a log, so an attempt in flight is never reused."""
        directory = self.key_dir(key)
        if not directory.is_dir():
            return 1
        numbers = [int(match[1]) for path in directory.iterdir() if (match := _ATTEMPT_NAME.fullmatch(path.name))]
        return max(numbers, default=0) + 1

    def keys(self) -> list[str]:
        """The names of the key directories of the records directory, sorted; every other entry is skipped.

        A key directory is a directory (not a link to one) named by 64 lower-case hex digits, so the counter files of
        the canary, temporary files and anything a user left there are never taken for one. A records directory that
        does not exist holds none.

        Raises:
            OSError: The records directory exists but cannot be listed.
        """
        try:
            with os.scandir(self._root) as entries:
                return sorted(
                    entry.name
                    for entry in entries
                    if _KEY_DIRECTORY_NAME.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False)
                )
        except FileNotFoundError:
            return []

    def read_all(self, key: str, *, bounded: bool = False) -> list[StoredRecord]:
        """Every record of ``key``, oldest first.

        With ``bounded`` each record file is read as :func:`read_bounded_text` reads it, which is how a reader that must
        never hang reads a directory that a user can write to.

        Raises:
            VerificationStoreError: A record file is corrupt or is not a record of this key, or with ``bounded`` it is
                not a regular file or is larger than the cap.
        """
        directory = self.key_dir(key)
        if not directory.is_dir():
            return []
        stored = []
        for path in directory.iterdir():
            match = _RECORD_NAME.fullmatch(path.name)
            if match is None:
                continue
            try:
                document = json.loads(read_bounded_text(path) if bounded else path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise VerificationStoreError(f"{path} could not be read as JSON: {exc}.") from exc
            sequence = int(match[1])
            record = VerificationRecord.from_document(
                document, source=path, key=key, log=self.relative_log(key, sequence)
            )
            stored.append(StoredRecord(sequence, record))
        return sorted(stored, key=lambda item: item.sequence)

    def write(self, key: str, sequence: int, record: VerificationRecord) -> StoredRecord:
        """Write ``record`` as attempt ``sequence`` of ``key``: whole, read-only and never again.

        Raises:
            VerificationStoreError: Attempt ``sequence`` already has a record.
        """
        directory = self.ensure_key_dir(key)
        final = self._record_path(key, sequence)
        descriptor, temporary_name = tempfile.mkstemp(dir=directory, prefix=_TEMPORARY_PREFIX, suffix=_TEMPORARY_SUFFIX)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(record.to_document(), indent=2, sort_keys=True) + "\n")
            temporary.chmod(VERIFICATION_RECORD_FILE_MODE)
            try:
                os.link(temporary, final)
            except FileExistsError as exc:
                raise VerificationStoreError(f"{final} already exists; a record is written once.") from exc
        finally:
            temporary.unlink()
        return StoredRecord(sequence, record)

    def _running_path(self, key: str) -> Path:
        return self.key_dir(key) / VERIFICATION_RUNNING_FILE_NAME

    def read_running(self, key: str) -> RunningMarker | None:
        """The marker of a live run, or ``None`` when no run left one.

        Raises:
            VerificationStoreError: The marker file is corrupt.
        """
        path = self._running_path(key)
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise VerificationStoreError(f"{path} could not be read as JSON: {exc}.") from exc
        return RunningMarker.from_document(document, source=path)

    def write_running(self, key: str, marker: RunningMarker) -> None:
        """Replace the marker atomically, so a reader never sees half of it."""
        path = self._running_path(key)
        temporary = path.with_name(path.name + _TEMPORARY_SUFFIX)
        temporary.write_text(json.dumps(asdict(marker), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        temporary.replace(path)

    def clear_running(self, key: str) -> None:
        self._running_path(key).unlink(missing_ok=True)
