"""The one builder of the request that verifies a tier of a repository, whoever asks for it.

``run-verification``, ``run-tests``, ``read-unit`` and the check that git operations run before a commit all ask for
the record of the same code state, so they all build the request here. The caller passes the configuration and the
paths it reads, which keeps this module free of the command line module and of the git operations module.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from devbench.config_loader import RuntimeConfig, get_effective_verification
from devbench.verification.service import VerificationRequest
from devbench.verification.state import CodeStateError, devbench_owned_paths, resolve_toplevel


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
