"""The canary: how often the check before a commit runs the full tier again for a code state that already passed.

A counter in the records directory, ``canary.json``, counts the distinct code states that the check has looked at since
the last turn. Every look at a key that is not the one looked at last is one more unit. When the count reaches the
configured number and the key has a passing record, this look is the canary's turn: the count is reset first, so the
turn is used up at the first attempt and a retry never repeats a long suite, and then the caller runs the tier again.

The counter is the one file in the records directory that devbench rewrites, and a user of the machine can put
anything at its path, so it is read with the bounded read of the store and the paths that are opened for writing are
checked with ``lstat`` first: a pipe at either would block every commit. Whatever is wrong with the counter, the canary
is skipped and the commit goes on; devbench does not rewrite a file it cannot read.
"""

from __future__ import annotations

import json
import re
import stat
from enum import Enum
from pathlib import Path

from devbench.constants import (
    VERIFICATION_CANARY_FILE_NAME,
    VERIFICATION_CANARY_LOCK_FILE_NAME,
    VERIFICATION_CANARY_LOCK_TIMEOUT_SECONDS,
    VERIFICATION_CANARY_STATE_VERSION,
    VERIFICATION_DIRECTORY_MODE,
    VERIFICATION_POLL_SECONDS,
)
from devbench.utils.io import atomic_write_text
from devbench.utils.locking import acquire_flock
from devbench.verification.store import UNTRUSTED_CONTENT_ERRORS, VerificationStoreError, read_bounded_text

_STATE_KEYS = frozenset({"version", "units_since_canary", "last_key"})
_KEY = re.compile(r"[0-9a-f]{64}")
_TEMPORARY_SUFFIX = ".tmp"


class Turn(Enum):
    """What the check does for this look at a code state."""

    FORCE = "force"
    ORDINARY = "ordinary"
    UNREADABLE = "unreadable"
    LOCKED = "locked"


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _read_state(path: Path) -> tuple[int, str | None]:
    """The count and the last key that ``path`` holds, or a fresh state when it does not exist.

    Raises:
        VerificationStoreError: The file is not a regular file, is too large or is not a counter.
        ValueError: The file is not JSON.
        RecursionError: The JSON is nested deeper than the interpreter reads.
    """
    try:
        path.lstat()
    except FileNotFoundError:
        return 0, None
    document = json.loads(read_bounded_text(path))
    if not isinstance(document, dict) or set(document) != _STATE_KEYS:
        raise VerificationStoreError(f"{path} is not a canary counter: it must hold exactly {sorted(_STATE_KEYS)}.")
    version, count, last_key = document["version"], document["units_since_canary"], document["last_key"]
    valid = (
        isinstance(version, int)
        and not isinstance(version, bool)
        and version == VERIFICATION_CANARY_STATE_VERSION
        and _is_count(count)
        and (last_key is None or (isinstance(last_key, str) and _KEY.fullmatch(last_key) is not None))
    )
    if not valid:
        raise VerificationStoreError(f"{path} is not a canary counter: a field is of the wrong kind.")
    return count, last_key


def _is_usable_for_writing(path: Path) -> bool:
    """Whether ``path`` is absent or a regular file: anything else (a link, a pipe, a directory) is never opened."""
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except FileNotFoundError:
        return True


def take_turn(
    records_root: Path,
    every: int,
    key: str,
    *,
    has_prior_pass: bool,
    lock_timeout_seconds: float = VERIFICATION_CANARY_LOCK_TIMEOUT_SECONDS,
) -> Turn:
    """Decide whether this look at ``key`` is the canary's turn, under the lock of the counter.

    A look at the key that was looked at last (a retried commit) changes nothing. Any other key is one more unit; when
    the count reaches ``every`` and ``has_prior_pass``, the turn is taken (the count is written as 0 first) and the
    result is :attr:`Turn.FORCE`. When the count reaches ``every`` and there is no passing record, the look is
    ordinary and the count stays above the bound, so the next key is due again.

    Args:
        records_root: The records directory, which is created for the user alone when it does not exist.
        every: The configured number of units between two turns, 1 or more.
        key: The key of the code state that is being looked at.
        has_prior_pass: Whether the decisive record of ``key`` is a pass.
        lock_timeout_seconds: The longest wait for the lock of the counter; 0 makes one attempt.

    Returns:
        :attr:`Turn.FORCE` or :attr:`Turn.ORDINARY`; or, when the counter cannot be used, :attr:`Turn.UNREADABLE`
        (it is not valid, the text is nested too deep to read, a path is not a regular file, or the file system
        refused) or :attr:`Turn.LOCKED` (the lock was not free in time). In those two cases nothing was written.
    """
    state_path = records_root / VERIFICATION_CANARY_FILE_NAME
    lock_path = records_root / VERIFICATION_CANARY_LOCK_FILE_NAME
    temporary_path = state_path.with_name(state_path.name + _TEMPORARY_SUFFIX)
    try:
        records_root.mkdir(parents=True, exist_ok=True, mode=VERIFICATION_DIRECTORY_MODE)
        if not (_is_usable_for_writing(lock_path) and _is_usable_for_writing(temporary_path)):
            return Turn.UNREADABLE
        with acquire_flock(lock_path, lock_timeout_seconds, VERIFICATION_POLL_SECONDS, "the canary counter is locked"):
            count, last_key = _read_state(state_path)
            if key == last_key:
                return Turn.ORDINARY
            count += 1
            force = count >= every and has_prior_pass
            written = {
                "version": VERIFICATION_CANARY_STATE_VERSION,
                "units_since_canary": 0 if force else count,
                "last_key": key,
            }
            atomic_write_text(state_path, json.dumps(written, indent=2, sort_keys=True) + "\n")
            return Turn.FORCE if force else Turn.ORDINARY
    except TimeoutError:
        return Turn.LOCKED
    except UNTRUSTED_CONTENT_ERRORS:
        return Turn.UNREADABLE
