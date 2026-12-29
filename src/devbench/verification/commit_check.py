"""The check that git operations run after files are staged and before anything is committed or pushed.

With verification enabled for a repository, the tree that is about to be committed must be the tree that was verified,
and the full tier must have a passing record for it. The check ensures the record and then decides: a passing record
is used without running anything, a failing record refuses without a run, and with no record the tier runs once,
shared with any caller that is already running it, and its outcome decides. A refusal is a
:class:`VerificationRefusal` that the commands turn into exit code 1; it holds the facts, never a text that came from
a record or from another exception.
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import threading
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

from devbench.config_loader import RuntimeConfig, get_effective_verification
from devbench.constants import (
    VERIFICATION_CANARY_DEFECT_LOG_FORMAT,
    VERIFICATION_CANARY_DEFECT_TAG,
    VERIFICATION_CANARY_NOTE_ABORTED,
    VERIFICATION_CANARY_NOTE_LOCKED,
    VERIFICATION_CANARY_NOTE_LOG_FORMAT,
    VERIFICATION_CANARY_NOTE_RUNNING,
    VERIFICATION_CANARY_NOTE_TAG,
    VERIFICATION_CANARY_NOTE_UNREADABLE,
    VERIFICATION_COMMIT_CHECK_UNIT_ID,
    VERIFICATION_DRIFT_PATHS_MAX,
    VERIFICATION_KEY_DISPLAY_LENGTH,
    VERIFICATION_RECORDS_DIR_NAME,
    VERIFICATION_REFUSAL_ABORTED,
    VERIFICATION_REFUSAL_FAILED,
    VERIFICATION_REFUSAL_MOVED,
    VERIFICATION_REFUSAL_RECORD,
    VERIFICATION_REFUSAL_REQUEST,
    VERIFICATION_REFUSAL_RUNNING,
    VERIFICATION_REFUSAL_STATE,
    VERIFICATION_REFUSAL_UNSTAGED,
    VERIFICATION_RESULT_FAIL,
    VERIFICATION_RESULT_PASS,
    VERIFICATION_TIER_FULL,
)
from devbench.verification.canary import Turn, take_turn
from devbench.verification.request import build_request
from devbench.verification.runner import raise_on_termination
from devbench.verification.service import VerificationOutcome, ensure_record, keyed_state
from devbench.verification.state import CodeStateError, tree_diff_paths
from devbench.verification.store import RecordStore, StoredRecord, VerificationStoreError, decisive_record

logger = logging.getLogger(__name__)


# The public name VerificationRefusal is the one the commands and the tests use. The class carries the Error suffix
# that pep8-naming (N818) requires of an Exception subclass, and the public name is bound to it directly below.
class VerificationRefusalError(RuntimeError):
    """The tree about to be committed has no passing full-tier record, or the check could not be made.

    Attributes:
        reason: One of the eight ``VERIFICATION_REFUSAL_*`` reasons.
        key: The first digits of the key of the tree, when it was computed.
        result: The result of the record that refused, when there is one.
        abort_reason: Why that record was aborted, when it was.
        log: The log of that record, relative to the workspace, as ``run-verification`` prints it.
        paths: The repository paths that differ between the staged tree and the verified tree, at most
            ``VERIFICATION_DRIFT_PATHS_MAX``.
    """

    def __init__(
        self,
        reason: str,
        *,
        key: str | None = None,
        result: str | None = None,
        abort_reason: str | None = None,
        log: str | None = None,
        paths: Sequence[str] = (),
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.key = key
        self.result = result
        self.abort_reason = abort_reason
        self.log = log
        self.paths = tuple(paths)


VerificationRefusal = VerificationRefusalError


@contextlib.contextmanager
def _termination_window() -> Iterator[None]:
    """Turn SIGINT and SIGTERM into a stop of the run for the length of the block, where a handler can be installed.

    Only the main thread can install a handler; any other thread runs the check without one.
    """
    if threading.current_thread() is threading.main_thread():
        with raise_on_termination():
            yield
    else:
        yield


def _refuse_for(error: Exception, reason: str) -> VerificationRefusal:
    """The refusal of ``reason``, after the text of ``error``, which can quote a path or a record, went to the log."""
    logger.warning("verification before a commit: %r", str(error))
    return VerificationRefusal(reason)


def _decide(outcome: VerificationOutcome, key: str, store: RecordStore, workspace_root: Path) -> None:
    """Return when ``outcome`` is a passing record of ``key``; raise the refusal that its other forms are."""
    shown = key[:VERIFICATION_KEY_DISPLAY_LENGTH]
    if outcome.key != key:
        raise VerificationRefusal(VERIFICATION_REFUSAL_MOVED, key=shown)
    if outcome.stored is None:
        raise VerificationRefusal(VERIFICATION_REFUSAL_RUNNING, key=shown)
    record = outcome.stored.record
    if record.tier != VERIFICATION_TIER_FULL:
        raise VerificationRefusal(VERIFICATION_REFUSAL_RECORD, key=shown)
    if record.result == VERIFICATION_RESULT_PASS:
        return
    facts = {
        "key": shown,
        "result": record.result,
        "log": store.log_path(key, outcome.stored.sequence).relative_to(workspace_root).as_posix(),
    }
    if record.result == VERIFICATION_RESULT_FAIL:
        raise VerificationRefusal(VERIFICATION_REFUSAL_FAILED, **facts)
    raise VerificationRefusal(VERIFICATION_REFUSAL_ABORTED, abort_reason=record.abort_reason, **facts)


def _note(key: str, reason: str) -> None:
    """Log that the canary could not do its work for ``key``: fixed fields only."""
    logger.warning(
        VERIFICATION_CANARY_NOTE_LOG_FORMAT,
        VERIFICATION_CANARY_NOTE_TAG,
        key[:VERIFICATION_KEY_DISPLAY_LENGTH],
        reason,
    )


def _forcing_pass(
    runtime_config: RuntimeConfig, store: RecordStore, records_root: Path, key: str
) -> StoredRecord | None:
    """The passing record of ``key`` that the tier is run again against, when this look is the canary's turn.

    ``None`` when no canary is configured (nothing is read or written then), when the look is not the turn, or when
    the counter cannot be used, which is noted and never stops the commit.
    """
    every = runtime_config.verification.canary_every_n_units
    if every is None:
        return None
    decisive = decisive_record(store.read_all(key))
    prior = decisive if decisive is not None and decisive.record.result == VERIFICATION_RESULT_PASS else None
    turn = take_turn(records_root, every, key, has_prior_pass=prior is not None)
    if turn is Turn.UNREADABLE:
        _note(key, VERIFICATION_CANARY_NOTE_UNREADABLE)
    elif turn is Turn.LOCKED:
        _note(key, VERIFICATION_CANARY_NOTE_LOCKED)
    return prior if turn is Turn.FORCE else None


def _settle_forced(outcome: VerificationOutcome, key: str, prior: StoredRecord) -> VerificationOutcome:
    """What decides the commit after the tier ran again for ``key``, which had the passing record ``prior``.

    A failure is a disagreement between two runs of the same code: it is logged as a defect of the mechanism and
    decides, so the commit is refused. A run that was aborted or never finished proved nothing, so the earlier pass
    stays in force, and the note says so.
    """
    stored = outcome.stored
    if outcome.key != key or (stored is not None and stored.record.result == VERIFICATION_RESULT_PASS):
        return outcome
    if stored is not None and stored.record.result == VERIFICATION_RESULT_FAIL:
        logger.warning(
            VERIFICATION_CANARY_DEFECT_LOG_FORMAT,
            VERIFICATION_CANARY_DEFECT_TAG,
            key[:VERIFICATION_KEY_DISPLAY_LENGTH],
            prior.sequence,
            stored.sequence,
        )
        return outcome
    _note(key, VERIFICATION_CANARY_NOTE_RUNNING if stored is None else VERIFICATION_CANARY_NOTE_ABORTED)
    return VerificationOutcome(key, prior, cached=True, waited_seconds=outcome.waited_seconds)


def require_verified_tree(
    repo: str,
    repo_path: Path,
    *,
    runtime_config: RuntimeConfig,
    workspace_root: Path,
    backlog_root: Path,
    backlog_index: Path,
    log_file: Callable[[], Path],
    default_timeout_seconds: int,
) -> None:
    """Return when the tree that ``repo_path`` is about to commit has a passing full-tier record, else refuse.

    Called with the files staged, before anything is committed. With verification not enabled for ``repo`` it returns
    before any git command. Otherwise the staged tree must equal the working tree that the record is keyed by, and
    the full tier must have a passing record for it; with no record the tier runs once, shared with a caller that is
    already running it, and its outcome decides.

    With ``verification.canary_every_n_units`` set, one look in that many at a tree that already has a passing record
    runs the tier again first (see :mod:`devbench.verification.canary`): a failure of that run refuses the commit and
    is logged as a defect, and a run that is aborted or unfinished leaves the earlier pass in force.

    Args:
        repo: Canonical ``org/repo`` name.
        repo_path: The repository checkout.
        runtime_config: Where the verification settings of ``repo`` are read.
        workspace_root: The workspace, which holds the records.
        backlog_root: The backlog directory, which is not code.
        backlog_index: The backlog index file, which is not code.
        log_file: Gives the path of the orchestrator log, which is not code.
        default_timeout_seconds: The time bound of a tier that declares none.

    Raises:
        VerificationRefusal: The request could not be made, the code state or a record could not be read, the staged
            tree is not the verified tree, the key moved while the record was being made, or the record is a fail,
            is aborted or is still being made by another caller.
    """
    if not get_effective_verification(repo, runtime_config).enabled:
        return
    request = build_request(
        VERIFICATION_COMMIT_CHECK_UNIT_ID,
        repo,
        repo_path,
        tier=VERIFICATION_TIER_FULL,
        no_cache=False,
        runtime_config=runtime_config,
        workspace_root=workspace_root,
        backlog_root=backlog_root,
        backlog_index=backlog_index,
        log_file=log_file,
        default_timeout_seconds=default_timeout_seconds,
    )
    if isinstance(request, str):
        logger.warning("verification before a commit: %r", request)
        raise VerificationRefusal(VERIFICATION_REFUSAL_REQUEST)
    records_root = workspace_root / VERIFICATION_RECORDS_DIR_NAME
    store = RecordStore(records_root)
    try:
        keyed = keyed_state(request)
        key = keyed.key.digest
        state = keyed.state
        if state.staged_tree != state.worktree_tree:
            paths = tree_diff_paths(
                request.toplevel, state.staged_tree, state.worktree_tree, VERIFICATION_DRIFT_PATHS_MAX
            )
            raise VerificationRefusal(
                VERIFICATION_REFUSAL_UNSTAGED, key=key[:VERIFICATION_KEY_DISPLAY_LENGTH], paths=paths
            )
        earlier_pass = _forcing_pass(runtime_config, store, records_root, key)
        with _termination_window():
            outcome = ensure_record(
                request if earlier_pass is None else dataclasses.replace(request, no_cache=True), store
            )
        if earlier_pass is not None:
            outcome = _settle_forced(outcome, key, earlier_pass)
    except CodeStateError as exc:
        raise _refuse_for(exc, VERIFICATION_REFUSAL_STATE) from None
    except VerificationStoreError as exc:
        raise _refuse_for(exc, VERIFICATION_REFUSAL_RECORD) from None
    _decide(outcome, key, store, workspace_root)
