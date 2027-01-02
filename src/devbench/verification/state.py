"""The code state of a repository: the tree of what is staged and the tree of the whole working tree.

A state is two git tree ids, so it can be compared with ``git write-tree`` at commit time:

* the staged tree is what the index holds;
* the worktree tree is what ``git add -A`` would stage: the index, the working-tree edits and the untracked files
  that are not ignored.

Both are computed on a private copy of the index. The real index and the working tree are never written; the trees
are written to the object store, and so is one loose blob for each modified or untracked, unignored file, once per
distinct content. ``git gc`` removes these objects only after ``gc.pruneExpire``, two weeks by default.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from devbench.constants import (
    HOOK_LOG_FILENAME,
    VERIFICATION_ESCALATE_PATHSPEC_TEMPLATE,
    VERIFICATION_EXCLUDE_GLOB_TEMPLATE,
    VERIFICATION_EXCLUDE_LITERAL_TEMPLATE,
    VERIFICATION_GIT_TIMEOUT_SECONDS,
    VERIFICATION_INDEX_ENV_VAR,
    WORKSPACE_STATE_DIR_NAME,
)
from devbench.git_worktree import WORKTREE_DIR_NAME
from devbench.utils.process import run_command


class CodeStateError(RuntimeError):
    """The code state of a repository could not be computed."""


@dataclass(frozen=True)
class CodeState:
    """The staged tree and the worktree tree of a repository, as git tree ids."""

    staged_tree: str
    worktree_tree: str


def _git(args: Sequence[str], cwd: Path, env: dict[str, str] | None = None) -> str:
    return_code, stdout, stderr = run_command(
        ["git", *args], cwd=cwd, timeout=VERIFICATION_GIT_TIMEOUT_SECONDS, env=env
    )
    if return_code != 0:
        raise CodeStateError(f"git {' '.join(args)} failed in {cwd} (exit {return_code}): {stderr.strip()}")
    return stdout.strip()


def resolve_toplevel(repo_path: Path) -> Path:
    """The top level of the repository that contains ``repo_path``, which may be a symlink or a subdirectory."""
    return Path(_git(["rev-parse", "--show-toplevel"], repo_path))


def build_exclude_pathspecs(owned_paths: Sequence[str], declared_globs: Sequence[str]) -> list[str]:
    """Pathspecs that keep devbench's own paths (taken literally) and the declared globs out of the worktree tree."""
    return [
        *(VERIFICATION_EXCLUDE_LITERAL_TEMPLATE.format(path=path) for path in owned_paths),
        *(VERIFICATION_EXCLUDE_GLOB_TEMPLATE.format(pattern=pattern) for pattern in declared_globs),
    ]


def devbench_owned_paths(
    toplevel: Path, workspace_root: Path, backlog_root: Path, backlog_index: Path, log_file: Path
) -> list[str]:
    """The paths devbench itself writes that lie inside ``toplevel``, relative to it.

    They are the workspace state directory, the worktrees directory, the hook log, the orchestrator log, the backlog
    index and the backlog directory. A repository whose checkout is the workspace root holds all of them, and a
    comment appended to a work unit must not change its code state. A path outside ``toplevel``, or ``toplevel``
    itself, is not listed. A symlink is listed by its own name, not by where it points.
    """
    resolved_toplevel = toplevel.resolve()
    owned: list[str] = []
    for path in (
        workspace_root / WORKSPACE_STATE_DIR_NAME,
        workspace_root / WORKTREE_DIR_NAME,
        workspace_root / HOOK_LOG_FILENAME,
        log_file,
        backlog_index,
        backlog_root,
    ):
        located = path.parent.resolve() / path.name
        if located != resolved_toplevel and located.is_relative_to(resolved_toplevel):
            owned.append(located.relative_to(resolved_toplevel).as_posix())
    return owned


def _unmerged_paths(toplevel: Path, env: dict[str, str]) -> list[str]:
    listing = _git(["ls-files", "--unmerged", "-z"], toplevel, env)
    return sorted({entry.split("\t", 1)[1] for entry in listing.split("\0") if entry})


def _write_tree(toplevel: Path, env: dict[str, str]) -> str:
    return_code, stdout, stderr = run_command(
        ["git", "write-tree"], cwd=toplevel, timeout=VERIFICATION_GIT_TIMEOUT_SECONDS, env=env
    )
    if return_code == 0:
        return stdout.strip()
    unmerged = _unmerged_paths(toplevel, env)
    if unmerged:
        raise CodeStateError(
            f"the index of {toplevel} has unmerged paths: {', '.join(unmerged)}. Resolve the conflict first."
        )
    raise CodeStateError(f"git write-tree failed in {toplevel} (exit {return_code}): {stderr.strip()}")


def compute_code_state(repo_path: Path, exclude_pathspecs: Sequence[str]) -> CodeState:
    """Compute the code state of the whole repository that contains ``repo_path``.

    Args:
        repo_path: A path inside the repository; the repository's top level is what is hashed.
        exclude_pathspecs: Pathspecs (see :func:`build_exclude_pathspecs`) left out of the worktree tree. A tracked
            path left out keeps its index version in both trees.

    Raises:
        CodeStateError: ``repo_path`` is not in a git repository, the index has unmerged paths, or git fails.
    """
    toplevel = resolve_toplevel(repo_path)
    real_index = Path(toplevel, _git(["rev-parse", "--git-path", "index"], toplevel))
    with tempfile.TemporaryDirectory(prefix="devbench-index-") as scratch:
        private_index = Path(scratch) / "index"
        if real_index.exists():
            shutil.copyfile(real_index, private_index)
        env = {**os.environ, VERIFICATION_INDEX_ENV_VAR: str(private_index)}
        staged_tree = _write_tree(toplevel, env)
        _git(["add", "-A", "--", ".", *exclude_pathspecs], toplevel, env)
        return CodeState(staged_tree=staged_tree, worktree_tree=_write_tree(toplevel, env))


def tree_diff_paths(repo_path: Path, before: str, after: str, limit: int) -> list[str]:
    """The first ``limit`` paths that differ between two trees of the repository that contains ``repo_path``."""
    listing = _git(["diff-tree", "-r", "--name-only", "-z", before, after], repo_path)
    return [path for path in listing.split("\0") if path][:limit]


def build_escalation_pathspecs(patterns: Sequence[str]) -> list[str]:
    """Git pathspecs that match the ``escalate_paths`` globs, which git reads relative to the repository root."""
    return [VERIFICATION_ESCALATE_PATHSPEC_TEMPLATE.format(pattern=pattern) for pattern in patterns]


def changed_paths(toplevel: Path, worktree_tree: str, pathspecs: Sequence[str] = ()) -> list[str]:
    """Every path that differs between ``HEAD`` and ``worktree_tree``, relative to the repository root, as git names it.

    ``HEAD`` is the base because it is cumulative: it holds everything changed since the last commit, whatever was
    verified since. Deleted paths are listed, and so are untracked ones; devbench's own paths and the declared excludes
    are not in the tree. The names are read as git writes them, NUL separated, and none is stripped, so a name that
    starts or ends with a space, or holds a newline, comes back as it is.

    Args:
        toplevel: The repository top level, which ``pathspecs`` are relative to.
        worktree_tree: The worktree tree of the code state (:attr:`CodeState.worktree_tree`).
        pathspecs: Narrow the listing to these git pathspecs (see :func:`build_escalation_pathspecs`); none lists all.

    Raises:
        CodeStateError: Git fails (a repository with no commit, a pathspec git rejects) or prints a name that is not
            text.
    """
    # The `--` ends the revisions, so a root entry named like one (`HEAD`) is a path and not an ambiguous argument.
    command = ["git", "diff-tree", "-r", "--name-only", "-z", "HEAD", worktree_tree, "--", *pathspecs]
    try:
        return_code, stdout, stderr = run_command(command, cwd=toplevel, timeout=VERIFICATION_GIT_TIMEOUT_SECONDS)
    except UnicodeDecodeError as exc:
        raise CodeStateError(f"git diff-tree printed a path that is not text in {toplevel}.") from exc
    if return_code != 0:
        raise CodeStateError(f"git diff-tree failed in {toplevel} (exit {return_code}): {stderr.strip()}")
    return [path for path in stdout.split("\0") if path]
