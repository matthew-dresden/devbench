"""A read-only look at what is known about a code state: the record of it, or the run that is making one.

``look_up`` computes the key of a request exactly as a run does, reads the records of that key and probes its lock,
and reports one of five statuses by precedence: ``pass`` or ``fail`` (the newest record that decided), else ``running``
(a run holds the key's lock), else ``aborted`` (the newest record), else ``none``. It starts no verification command,
writes no record, lock, marker or log and never raises (computing the state writes git objects, as a run does): when
the state or the records cannot be read it reports ``none`` with one of two fixed phrases, never the text of the
failure, which can quote what a record holds.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from devbench.constants import (
    VERIFICATION_ERROR_CODE_STATE,
    VERIFICATION_ERROR_RECORD,
    VERIFICATION_KEY_DISPLAY_LENGTH,
    VERIFICATION_READ_REQUEST_TEMPLATE,
    VERIFICATION_STATUS_NONE,
    VERIFICATION_STATUS_RUNNING,
)
from devbench.verification.service import VerificationRequest, keyed_state
from devbench.verification.state import CodeStateError
from devbench.verification.store import RecordStore, StoredRecord, VerificationStoreError, decisive_record


def _report(
    tier: str,
    unit_id: str,
    *,
    status: str,
    key: str | None,
    cached: bool | None,
    numbers: dict[str, Any] | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """The report, with its keys in the order a reader is told; ``numbers`` fill in the record's own values."""
    report: dict[str, Any] = {
        "tier": tier,
        "status": status,
        "key": None if key is None else key[:VERIFICATION_KEY_DISPLAY_LENGTH],
        "cached": cached,
        "duration_seconds": None,
        "log": None,
        "request": VERIFICATION_READ_REQUEST_TEMPLATE.format(unit_id=unit_id),
    }
    report.update(numbers or {})
    if error is not None:
        report["error"] = error
    return report


def unavailable(tier: str, unit_id: str, error: str) -> dict[str, Any]:
    """The report of a lookup that could not finish: ``none``, no key, and ``error``, a fixed phrase."""
    return _report(tier, unit_id, status=VERIFICATION_STATUS_NONE, key=None, cached=None, error=error)


def _numbers_of(stored: StoredRecord, digest: str, store: RecordStore, workspace_root: Path) -> dict[str, Any]:
    """The duration as the run block prints it, and the log as the run block names it."""
    return {
        "duration_seconds": float(f"{stored.record.duration_seconds:.1f}"),
        "log": store.log_path(digest, stored.sequence).relative_to(workspace_root).as_posix(),
    }


def look_up(request: VerificationRequest, store: RecordStore, workspace_root: Path) -> dict[str, Any]:
    """Report what ``store`` knows about ``request``'s code state, as the ``verification`` object of ``read-unit``.

    Args:
        request: The tier, repository and unit to report on; ``no_cache`` and the commands play no part.
        store: The records directory of the workspace.
        workspace_root: The directory that ``log`` is reported relative to.

    Returns:
        ``tier``, ``status``, ``key`` (the first 12 hex digits of it), ``cached``, ``duration_seconds``, ``log`` and
        ``request``, in that order, and a last key ``error`` only when the lookup could not finish. ``cached`` is
        true when a plain ``run-tests`` would serve the record, false when it would run or wait, null for ``none``.
        ``duration_seconds`` and ``log`` are the record's, null for ``running`` and ``none``.
    """
    tier, unit_id = request.tier, request.unit_id
    try:
        digest = keyed_state(request).key.digest
    except (CodeStateError, OSError):
        return unavailable(tier, unit_id, VERIFICATION_ERROR_CODE_STATE)
    try:
        records = store.read_all(digest)
        decisive = decisive_record(records)
        running = decisive is None and store.lock_is_held(digest)
    except (VerificationStoreError, OSError, RecursionError):
        return _report(
            tier, unit_id, status=VERIFICATION_STATUS_NONE, key=digest, cached=None, error=VERIFICATION_ERROR_RECORD
        )
    if decisive is not None:
        numbers = _numbers_of(decisive, digest, store, workspace_root)
        return _report(tier, unit_id, status=decisive.record.result, key=digest, cached=True, numbers=numbers)
    if running:
        return _report(tier, unit_id, status=VERIFICATION_STATUS_RUNNING, key=digest, cached=False)
    if records:
        numbers = _numbers_of(records[-1], digest, store, workspace_root)
        return _report(tier, unit_id, status=records[-1].record.result, key=digest, cached=False, numbers=numbers)
    return _report(tier, unit_id, status=VERIFICATION_STATUS_NONE, key=digest, cached=None)
