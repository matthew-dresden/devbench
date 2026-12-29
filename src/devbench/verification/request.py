"""The one builder of the request that verifies a tier of a repository, whoever asks for it.

``run-verification``, ``run-tests``, ``read-unit`` and the check that git operations run before a commit all ask for
the record of the same code state, so they all build the request here. The caller passes the configuration and the
paths it reads, which keeps this module free of the command line module and of the git operations module.

A request for the ``fast`` tier is then resolved by :func:`resolve_fast_request`, which decides what runs: the fast
commands that the task-type policy keeps, with the selector's lines substituted, or the ``full`` tier, which is what
runs whenever the fast tier cannot decide (every failure goes toward more verification) and when a changed path
matches an escalation glob. A request for the ``full`` tier is never resolved.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from devbench.config_loader import EffectiveVerification, RuntimeConfig, get_effective_verification
from devbench.constants import (
    VERIFICATION_FALLBACK_CHANGED_PATHS_UNAVAILABLE,
    VERIFICATION_FALLBACK_LOG_FORMAT,
    VERIFICATION_FALLBACK_NO_APPLICABLE_COMMANDS,
    VERIFICATION_FALLBACK_SELECTOR_NOT_DECLARED,
    VERIFICATION_FALLBACK_TAG,
    VERIFICATION_REASON_ESCALATION,
    VERIFICATION_REASON_SELECTED,
    VERIFICATION_REASON_UNSELECTED,
    VERIFICATION_TIER_FAST,
)
from devbench.verification.key import Selection, describe_selection
from devbench.verification.policy import FastCommand, decide
from devbench.verification.selector import SelectionFallbackError, run_selector, substitute, takes_selection
from devbench.verification.service import VerificationRequest, code_state_of
from devbench.verification.state import (
    CodeState,
    CodeStateError,
    build_escalation_pathspecs,
    changed_paths,
    devbench_owned_paths,
    resolve_toplevel,
)

logger = logging.getLogger(__name__)


def build_request(
    unit_id: str,
    repo: str,
    repo_path: Path,
    *,
    tier: str,
    no_cache: bool,
    runtime_config: RuntimeConfig,
    workspace_root: Path,
    backlog_root: Path,
    backlog_index: Path,
    log_file: Callable[[], Path],
    default_timeout_seconds: int,
) -> VerificationRequest | str:
    """The request to verify ``tier`` of ``repo``, or the one line of text that says why it cannot be made.

    Nothing is printed: the caller decides what the refusal means.

    Args:
        unit_id: The unit that asks, or the label of whoever asks when no unit does.
        repo: Canonical ``org/repo`` name.
        repo_path: The repository checkout.
        tier: The tier name.
        no_cache: Run the tier again even when a decisive record exists.
        runtime_config: Where the verification settings of ``repo`` are read.
        workspace_root: The workspace, whose state paths are not code.
        backlog_root: The backlog directory, which is not code either.
        backlog_index: The backlog index file.
        log_file: Gives the path of the orchestrator log. It is called only when the request can be made, so a
            caller whose repository has verification off never resolves it.
        default_timeout_seconds: The time bound of a tier that declares none.
    """
    settings = get_effective_verification(repo, runtime_config)
    if not settings.enabled:
        return f"verification is not enabled for {repo}"
    declared = settings.tiers.get(tier)
    if declared is None:
        return f"verification tier '{tier}' is not declared for {repo}"
    try:
        toplevel = resolve_toplevel(repo_path)
    except CodeStateError as exc:
        return str(exc)
    owned = devbench_owned_paths(toplevel, workspace_root, backlog_root, backlog_index, log_file())
    return VerificationRequest(
        repo=repo,
        tier=tier,
        unit_id=unit_id,
        checkout_path=repo_path,
        toplevel=toplevel,
        owned_paths=tuple(owned),
        commands=declared.commands,
        key_files=settings.key_files,
        exclude=settings.exclude,
        timeout_seconds=default_timeout_seconds if declared.timeout_seconds is None else declared.timeout_seconds,
        no_cache=no_cache,
    )


@dataclass(frozen=True)
class FastResolution:
    """What a request for the fast tier is answered with.

    Attributes:
        request: The request to run: the fast request with the commands that stay and the selection substituted, or
            the full request (``tier`` is ``full``) when the fast tier could not decide or a path escalated.
        state: The code state that the decision was made on, to hand to ``ensure_record``; ``None`` when the decision
            needed none.
        reason: ``selected``, ``unselected`` or ``escalation``, or one of the fallback reasons.
        fallback: Whether the request fell back to the full tier because the fast tier could not decide.
    """

    request: VerificationRequest
    state: CodeState | None
    reason: str
    fallback: bool


def resolve_fast_request(
    fast: VerificationRequest,
    *,
    settings: EffectiveVerification,
    task_type: str | None,
    production_rows: bool,
    build_full: Callable[[], VerificationRequest | str],
) -> FastResolution | str:
    """Decide what a request for the fast tier runs, cheapest check first.

    The task-type policy keeps some of the fast commands (none left, or a command that takes a selection with no
    selector declared, falls back). Then the code state is computed once, and changed paths that match an
    ``escalate_paths`` glob run the full tier, before the selector can run. Last, when a command that stays takes a
    selection, the changed paths go to the selector and its lines are substituted. The paths are listed, and the
    state computed, only when escalation or a selection needs them. A fallback is logged once; an escalation is not
    a failure and is not logged.

    Args:
        fast: The request for the fast tier, as :func:`build_request` made it.
        settings: The verification settings of the repository: the selector and its bound, and the escalation globs.
        task_type: The unit's declared task type, or ``None`` when it declares none.
        production_rows: Whether the unit's Changes Manifest holds a production-source row.
        build_full: Builds the request for the full tier, with the same ``no_cache``.

    Returns:
        The resolution, or the line of text that says why the full request cannot be made.

    Raises:
        CodeStateError: The code state could not be computed (not a repository, unmerged paths, git failed).
    """
    declared = settings.tiers[VERIFICATION_TIER_FAST]
    decision = decide(task_type, production_rows, [FastCommand(text, takes_selection(text)) for text in fast.commands])
    selector = declared.select if decision.selection else None
    if not decision.commands:
        return _as_full(fast, build_full, None, VERIFICATION_FALLBACK_NO_APPLICABLE_COMMANDS, fallback=True)
    if decision.selection and selector is None:
        return _as_full(fast, build_full, None, VERIFICATION_FALLBACK_SELECTOR_NOT_DECLARED, fallback=True)
    state = code_state_of(fast) if settings.escalate_paths or selector is not None else None
    selected = None
    if state is not None:
        try:
            if settings.escalate_paths and changed_paths(
                fast.toplevel, state.worktree_tree, build_escalation_pathspecs(settings.escalate_paths)
            ):
                return _as_full(fast, build_full, state, VERIFICATION_REASON_ESCALATION, fallback=False)
            if selector is not None:
                selected = _select(fast, state, selector, declared.select_timeout_seconds)
        except CodeStateError:
            return _as_full(fast, build_full, state, VERIFICATION_FALLBACK_CHANGED_PATHS_UNAVAILABLE, fallback=True)
        except SelectionFallbackError as exc:
            return _as_full(fast, build_full, state, exc.reason, fallback=True)
    commands = tuple(command.text for command in decision.commands)
    if selected is None:
        resolved, reason = replace(fast, commands=commands), VERIFICATION_REASON_UNSELECTED
    else:
        lines, selection = selected
        substituted = tuple(substitute(command, lines) for command in commands)
        resolved, reason = replace(fast, commands=substituted, selection=selection), VERIFICATION_REASON_SELECTED
    return FastResolution(resolved, state, reason, False)


def _select(
    fast: VerificationRequest, state: CodeState, selector: str, timeout_seconds: int
) -> tuple[tuple[str, ...], Selection]:
    """The lines that ``selector`` prints for every path changed since ``HEAD``, and the digests that key them.

    Raises:
        CodeStateError: The changed paths cannot be listed.
        SelectionFallbackError: A path holds a newline, or the selector fails (see :func:`run_selector`).
    """
    lines = run_selector(
        selector,
        cwd=fast.checkout_path,
        paths=changed_paths(fast.toplevel, state.worktree_tree),
        timeout_seconds=timeout_seconds,
    )
    return lines, describe_selection(selector, lines)


def _as_full(
    fast: VerificationRequest,
    build_full: Callable[[], VerificationRequest | str],
    state: CodeState | None,
    reason: str,
    *,
    fallback: bool,
) -> FastResolution | str:
    """The resolution that runs the full tier for ``reason``; a fallback is logged here, once, with fixed fields."""
    full = build_full()
    if isinstance(full, str):
        return full
    if fallback:
        logger.warning(VERIFICATION_FALLBACK_LOG_FORMAT, VERIFICATION_FALLBACK_TAG, fast.unit_id, fast.repo, reason)
    return FastResolution(full, state, reason, fallback)
