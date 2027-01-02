"""The service: give a caller the record of verifying one code state, and run the tier only when nobody has.

A caller computes the code state and the key, then looks for a record. A decisive one (``pass`` or ``fail``) is served
without taking any lock. Otherwise the caller takes the key's lock, which only one caller at a time can hold, and
either shares the record that another caller wrote while it waited or runs the tier itself. The kernel releases the
lock when its holder dies, so a lock is never stuck; a holder that died mid-run leaves a marker, and the next caller
turns that marker into an ``aborted`` record. Different keys have different locks and never wait for each other.
"""

from __future__ import annotations

import contextlib
import importlib.metadata
import os
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from devbench.constants import (
    PACKAGE_NAME,
    VERIFICATION_ABORT_CRASHED,
    VERIFICATION_ABORT_RUNNER_DIED,
    VERIFICATION_ABORT_STATE_CHANGED,
    VERIFICATION_DRIFT_PATHS_MAX,
    VERIFICATION_KEY_VERSION,
    VERIFICATION_KILL_GRACE_SECONDS,
    VERIFICATION_LOG_FILE_MODE,
    VERIFICATION_POLL_SECONDS,
    VERIFICATION_RECORD_VERSION,
    VERIFICATION_RESULT_ABORTED,
    VERIFICATION_WAIT_GRACE_SECONDS,
)
from devbench.utils.locking import acquire_flock
from devbench.verification.key import Selection, VerificationKey, compute_key
from devbench.verification.runner import RunOutcome, group_is_alive, run_commands
from devbench.verification.state import CodeState, build_exclude_pathspecs, compute_code_state, tree_diff_paths
from devbench.verification.store import (
    RecordStore,
    RunningMarker,
    StoredRecord,
    VerificationRecord,
    decisive_record,
)


@dataclass(frozen=True)
class VerificationRequest:
    """One caller's ask: the record of ``tier`` for the code state of ``toplevel``.

    Attributes:
        repo: Canonical ``org/repo`` name.
        tier: The tier name.
        unit_id: The work unit that asks; a record keeps the unit that ran it, and the key does not include it.
        checkout_path: Where the commands run.
        toplevel: The top level of the repository that contains ``checkout_path``; the whole of it is the code state.
        owned_paths: Paths inside ``toplevel`` that devbench writes itself, relative to it; they are not code.
        commands: The commands that run: the tier's declared commands, or for a fast request the ones its policy kept,
            with the selector's lines substituted.
        key_files: Repo-relative files whose contents join the key.
        exclude: Declared exclude globs.
        timeout_seconds: The bound on running the whole tier.
        no_cache: Run the tier again even when a decisive record exists.
        selection: The digests of the selector and of its output, when a selector decided ``commands``; they join the
            key.
    """

    repo: str
    tier: str
    unit_id: str
    checkout_path: Path
    toplevel: Path
    owned_paths: tuple[str, ...]
    commands: tuple[str, ...]
    key_files: tuple[str, ...]
    exclude: tuple[str, ...]
    timeout_seconds: int
    no_cache: bool
    selection: Selection | None = None


@dataclass(frozen=True)
class VerificationOutcome:
    """What a caller gets back.

    Attributes:
        key: The key of the code state, as a hex digest.
        stored: The record that answers the request, or ``None`` when the caller gave up waiting for a run that was
            still going.
        cached: Whether the record was served from the store without running or waiting.
        waited_seconds: How long the caller waited for the lock, or for the run it then gave up on.
    """

    key: str
    stored: StoredRecord | None
    cached: bool
    waited_seconds: float


@dataclass(frozen=True)
class KeyedState:
    """The code state that a request is about, and the key of it.

    Attributes:
        pathspecs: The pathspecs that kept devbench's own paths and the declared globs out of the state.
        state: The staged tree and the worktree tree of the repository.
        key: The key of the request for that state.
    """

    pathspecs: list[str]
    state: CodeState
    key: VerificationKey


def _exclude_pathspecs(request: VerificationRequest) -> list[str]:
    return build_exclude_pathspecs(request.owned_paths, request.exclude)


def code_state_of(request: VerificationRequest) -> CodeState:
    """Compute the code state of ``request``'s repository, with devbench's own paths and the declared excludes left out.

    Raises:
        CodeStateError: The code state could not be computed (not a repository, unmerged paths, git failed).
    """
    return compute_code_state(request.toplevel, _exclude_pathspecs(request))


def keyed_state(request: VerificationRequest, state: CodeState | None = None) -> KeyedState:
    """The code state of ``request``'s repository and the key of the request for it.

    The one place the key is computed, so that a run and a read-only lookup agree on it. A caller that has already
    computed the state of this request's repository (a request that chose its commands from it) passes it on, so that
    the state is computed once and the key, the selection and the drift check are about one tree.

    Args:
        request: What to key.
        state: The code state to key, when the caller has it; otherwise it is computed here.

    Raises:
        CodeStateError: The code state could not be computed (not a repository, unmerged paths, git failed), or a key
            file is not a regular file.
    """
    pathspecs = _exclude_pathspecs(request)
    if state is None:
        state = compute_code_state(request.toplevel, pathspecs)
    key = compute_key(
        repo=request.repo,
        tier=request.tier,
        state=state,
        toplevel=request.toplevel,
        commands=request.commands,
        key_files=request.key_files,
        exclude=request.exclude,
        selection=request.selection,
    )
    return KeyedState(pathspecs=pathspecs, state=state, key=key)


def _now() -> datetime:
    return datetime.now(UTC)


def _base_fields(
    request: VerificationRequest, key: VerificationKey, store: RecordStore, sequence: int
) -> dict[str, Any]:
    """The fields every record of ``key`` shares, whoever wrote it and however the attempt ended."""
    return {
        "record_version": VERIFICATION_RECORD_VERSION,
        "key": key.digest,
        "key_version": VERIFICATION_KEY_VERSION,
        "repo": request.repo,
        "tier": request.tier,
        "key_components": key.components.to_document(),
        "commands": list(request.commands),
        "log": store.relative_log(key.digest, sequence),
        "devbench_version": importlib.metadata.version(PACKAGE_NAME),
    }


def _reap_dead_run(
    request: VerificationRequest,
    key: VerificationKey,
    store: RecordStore,
    marker: RunningMarker,
    written: Sequence[StoredRecord],
) -> None:
    """Record the run that left ``marker`` as aborted: its runner died, as the free lock proves.

    No process is signalled. A group can outlive its runner, and a recycled id is never safe to kill, so the record
    only says whether the group still has members. A runner that died after it wrote its record only loses its marker.
    """
    digest = key.digest
    if all(stored.sequence != marker.sequence for stored in written):
        ended = _now()
        started = datetime.fromisoformat(marker.started_at)
        record = VerificationRecord(
            **_base_fields(request, key, store, marker.sequence),
            result=VERIFICATION_RESULT_ABORTED,
            abort_reason=VERIFICATION_ABORT_RUNNER_DIED,
            exit_code=None,
            failed_command_index=None,
            drift_paths=[],
            orphan_possible=marker.process_group is not None and group_is_alive(marker.process_group),
            started_at=marker.started_at,
            ended_at=ended.isoformat(),
            duration_seconds=(ended - started).total_seconds(),
            unit_id=marker.unit_id,
            host_load_start=marker.host_load_start,
        )
        store.write(digest, marker.sequence, record)
    store.clear_running(digest)


def _detect_drift(
    request: VerificationRequest, before: CodeState, pathspecs: Sequence[str], outcome: RunOutcome
) -> tuple[RunOutcome, list[str]]:
    """Turn a finished run into ``aborted`` when the commands changed the code state they ran against.

    A run that is already aborted keeps its reason. A state that was changed and changed back is not detected.
    """
    if outcome.result == VERIFICATION_RESULT_ABORTED:
        return outcome, []
    after = compute_code_state(request.toplevel, pathspecs)
    if after.worktree_tree == before.worktree_tree:
        return outcome, []
    drift = tree_diff_paths(request.toplevel, before.worktree_tree, after.worktree_tree, VERIFICATION_DRIFT_PATHS_MAX)
    return replace(outcome, result=VERIFICATION_RESULT_ABORTED, abort_reason=VERIFICATION_ABORT_STATE_CHANGED), drift


def _run_tier(
    request: VerificationRequest,
    key: VerificationKey,
    state: CodeState,
    pathspecs: Sequence[str],
    store: RecordStore,
    kill_grace_seconds: float,
) -> StoredRecord:
    """Run the tier while holding the key's lock, and write the record of how it ended."""
    digest = key.digest
    sequence = store.next_sequence(digest)
    log_path = store.log_path(digest, sequence)
    log_path.touch(mode=VERIFICATION_LOG_FILE_MODE)
    started_at = _now()
    marker = RunningMarker(
        sequence=sequence,
        started_at=started_at.isoformat(),
        unit_id=request.unit_id,
        tier=request.tier,
        runner_pid=os.getpid(),
        host_load_start=list(os.getloadavg()),
    )
    store.write_running(digest, marker)
    base = _base_fields(request, key, store, sequence)
    started = time.monotonic()
    try:
        outcome = run_commands(
            request.commands,
            cwd=request.checkout_path,
            log_path=log_path,
            timeout_seconds=request.timeout_seconds,
            kill_grace_seconds=kill_grace_seconds,
            on_process_group=lambda group: store.write_running(digest, replace(marker, process_group=group)),
        )
        outcome, drift_paths = _detect_drift(request, state, pathspecs, outcome)
    except Exception:
        crashed = RunOutcome(VERIFICATION_RESULT_ABORTED, VERIFICATION_ABORT_CRASHED, None, None)
        _write_record(store, digest, sequence, base, marker, started, crashed, [])
        raise
    return _write_record(store, digest, sequence, base, marker, started, outcome, drift_paths)


def _write_record(
    store: RecordStore,
    digest: str,
    sequence: int,
    base: dict[str, Any],
    marker: RunningMarker,
    started: float,
    outcome: RunOutcome,
    drift_paths: list[str],
) -> StoredRecord:
    record = VerificationRecord(
        **base,
        result=outcome.result,
        abort_reason=outcome.abort_reason,
        exit_code=outcome.exit_code,
        failed_command_index=outcome.failed_command_index,
        drift_paths=drift_paths,
        orphan_possible=False,
        started_at=marker.started_at,
        ended_at=_now().isoformat(),
        duration_seconds=time.monotonic() - started,
        unit_id=marker.unit_id,
        host_load_start=marker.host_load_start,
    )
    stored = store.write(digest, sequence, record)
    store.clear_running(digest)
    return stored


def ensure_record(
    request: VerificationRequest,
    store: RecordStore,
    *,
    kill_grace_seconds: float = VERIFICATION_KILL_GRACE_SECONDS,
    wait_grace_seconds: float = VERIFICATION_WAIT_GRACE_SECONDS,
    state: CodeState | None = None,
) -> VerificationOutcome:
    """Return the record of ``request.tier`` for the current code state, running the tier only when nobody has.

    A decisive record is served unless ``request.no_cache``. Otherwise the caller waits for the key's lock for at
    most the tier's time bound plus ``wait_grace_seconds``. A caller that waited returns the newest record written
    while it waited, whatever its result, so N callers cause one run; a caller that finds nothing newer than what it
    saw on arrival runs the tier. A caller that gave up waiting gets an outcome without a record.

    Args:
        request: What to verify and for whom.
        store: The records directory of the workspace.
        kill_grace_seconds: How long a process group gets to stop after SIGTERM before SIGKILL.
        wait_grace_seconds: Added to the tier's time bound to make the longest wait for another caller's run.
        state: The code state of the request's repository when the caller has computed it already; it is keyed and
            checked for drift instead of a state computed here.

    Raises:
        CodeStateError: The code state could not be computed (not a repository, unmerged paths, git failed), or a
            key file is not a regular file.
        VerificationStoreError: A record or marker in the store is corrupt.
        Exception: Whatever went wrong while the commands ran, after the attempt was recorded as ``aborted/crashed``.
    """
    keyed = keyed_state(request, state)
    digest = keyed.key.digest
    arrival = time.monotonic()
    seen = store.read_all(digest)
    if not request.no_cache and (decisive := decisive_record(seen)) is not None:
        return VerificationOutcome(digest, decisive, cached=True, waited_seconds=0.0)
    seen_sequence = seen[-1].sequence if seen else 0
    store.ensure_key_dir(digest)
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(
                acquire_flock(
                    store.lock_path(digest),
                    request.timeout_seconds + wait_grace_seconds,
                    VERIFICATION_POLL_SECONDS,
                    f"verification {digest[:12]} is still running",
                )
            )
        except TimeoutError:
            return VerificationOutcome(digest, None, cached=False, waited_seconds=time.monotonic() - arrival)
        waited = time.monotonic() - arrival
        written = store.read_all(digest)
        marker = store.read_running(digest)
        if marker is not None:
            _reap_dead_run(request, keyed.key, store, marker, written)
        if written and written[-1].sequence > seen_sequence:
            return VerificationOutcome(digest, written[-1], cached=False, waited_seconds=waited)
        stored = _run_tier(request, keyed.key, keyed.state, keyed.pathspecs, store, kill_grace_seconds)
        return VerificationOutcome(digest, stored, cached=False, waited_seconds=waited)
