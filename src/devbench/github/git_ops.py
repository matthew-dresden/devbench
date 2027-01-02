"""Git operations module handling git and GitHub interactions.

All methods validate the target repository against the allow-list before
performing any operation.

Nothing leaves the machine unscanned (spec 2 FR-9). :meth:`GitOpsService.scan_before_push`
scans exactly what a push would upload. Two methods ask the broker for an object-uploading push:
:meth:`GitOpsService._push` (a branch, tag or lease push of one ref) and
:meth:`GitOpsService.mirror_checkpoints` (the checkpoint refs of the unit ids it is given; the broker scans them).

Every remote git and GitHub operation runs in the push broker (spec 2 FR-15), never in this process:
:meth:`GitOpsService._push`, :meth:`GitOpsService._gh`, the remote reads, the checkpoint mirror and the checkpoint
delete all call ``push_broker.client()``, and :meth:`GitOpsService._git` refuses every remote git subcommand. The scan
here is early feedback; the broker repeats it in its staging repository with its own verified gitleaks.
"""

import json
import logging
import re
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from devbench import push_broker, secret_scan
from devbench.config import (
    BACKLOG_INDEX,
    BACKLOG_ROOT,
    CHECK_QUORUM_POLL_INTERVAL_SECONDS,
    CHECK_QUORUM_STABLE_POLLS,
    CHECK_REGISTRATION_DELAY_SECONDS,
    CHECK_REGISTRATION_RETRIES,
    GITHUB_CHECK_TIMEOUT_SECONDS,
    REPO_LOCAL_PATHS,
    RUNTIME_CONFIG,
    TEST_TIMEOUT,
    WORKSPACE_ROOT,
    resolve_merge_strategy,
    validate_repo,
)
from devbench.config_loader import get_configured_default_branch
from devbench.constants import (
    BROKER_REMOTE_REFS_NAMESPACE,
    CHECKPOINT_PUSH_TIMEOUT_SECONDS,
    RAW_RESPONSE_PREVIEW_CHARS,
    SECRET_FIX_FORBIDDEN_FILE_NAMES,
    SECRET_FIX_FORBIDDEN_PATH_PREFIX,
    SECRET_SUPPRESSION_MARKER,
)
from devbench.git_quarantine import CHECKPOINT_REF_PREFIX, checkpoint_ref, find_checkpoint
from devbench.log_setup import _resolve_log_file
from devbench.utils.process import run_command
from devbench.verification.commit_check import require_verified_tree

# ---------------------------------------------------------------------------
# CIResult: structured return type for wait_for_checks_and_classify
# ---------------------------------------------------------------------------

#: Regex that matches the task-ID tag embedded in per-task commit messages,
#: e.g. ``[E3-F2-S1-T5]``.  Groups: (task_id,).
_TASK_MARKER_RE = re.compile(r"\[E\d+-F\d+-S\d+-T\d+\]")

#: CI check states that indicate a failing run.
_FAILING_CHECK_STATES: frozenset[str] = frozenset({"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED"})

#: db-328 / FR-15: conclusions on a `completed` check-run that count toward a
#: green head-SHA-pinned quorum in :meth:`GitOpsService._confirm_check_quorum`.
#: Any other conclusion on a completed run (failure, cancelled, timed_out,
#: action_required, stale) refuses the merge immediately.
_GOOD_CHECK_CONCLUSIONS: frozenset[str] = frozenset({"success", "neutral", "skipped"})

#: Git subcommands that touch a remote. :meth:`GitOpsService._git` refuses every one of them: remote work
#: runs in the push broker, which holds the GitHub token (spec 2 FR-15). The one exception it routes is the
#: checkpoint-ref delete form, which goes to the broker's ``delete_checkpoint`` operation.
_REMOTE_GIT_SUBCOMMANDS: frozenset[str] = frozenset({"push", "fetch", "pull", "ls-remote", "clone"})

#: Object types a remote ref may point at that ``git rev-list --not`` can exclude.
_EXCLUDABLE_OBJECT_TYPES: frozenset[str] = frozenset({"commit", "tag"})

#: Field and record separators for ``git log`` output; neither occurs in an ordinary commit message.
_LOG_FIELD_SEPARATOR = "\x1f"
_LOG_RECORD_SEPARATOR = "\x1e"

#: Git subcommands whose output ``GitOpsService._git`` may write to a log. They print object ids, branch names and
#: paths, and none of them runs a commit, checkout, merge or rebase hook. Of every other subcommand only the length of
#: each output stream is logged, so what a command prints (a commit message, a diff, the text of a hook) is not in the
#: ``git exit=`` record, and a subcommand that nobody classified is withheld too.
_GIT_SUBCOMMANDS_WITH_LOGGED_OUTPUT: frozenset[str] = frozenset({"rev-parse", "rev-list", "status"})

#: The options of a git command whose value is text a person wrote. The argument record and the failure text show the
#: length of that value, whether it is the next element (``-m <text>``) or part of the same one (``-m<text>``,
#: ``--message=<text>``).
_GIT_FREE_TEXT_OPTIONS: frozenset[str] = frozenset({"-m", "--message", "--author", "--trailer"})
_GIT_FREE_TEXT_ATTACHED_RE = re.compile(r"(-m|--message=|--author=|--trailer=)(.+)", re.DOTALL)

_gate_logger = logging.getLogger(__name__)


def _first_failing_job_link(checks: object, failing_states: AbstractSet[str]) -> str:
    """Return the link URL of the first failing check entry, or the empty string.

    Iterates *checks* (expected to be a ``list[dict]`` decoded from
    ``gh pr checks --json name,state,link``) and returns the first non-empty
    ``link`` value whose ``state`` is in *failing_states*.
    """
    if not isinstance(checks, list):
        return ""
    for check in checks:
        if not isinstance(check, dict):
            continue
        if check.get("state") in failing_states:
            link = str(check.get("link") or "")
            if link:
                return link
    return ""


def _extract_distinct_task_ids(log_text: str) -> list[str]:
    """Return deduplicated task IDs found in *log_text*, preserving first-seen order.

    Scans for ``[E<n>-F<n>-S<n>-T<n>]`` patterns and strips the brackets
    from each match before deduplication.
    """
    raw_matches = _TASK_MARKER_RE.findall(log_text)
    seen: set[str] = set()
    distinct: list[str] = []
    for m in raw_matches:
        task_id = m[1:-1]  # strip leading '[' and trailing ']'
        if task_id not in seen:
            seen.add(task_id)
            distinct.append(task_id)
    return distinct


def _git_argv_for_log(argv: Sequence[str]) -> list[str]:
    """Return *argv* with the value of each free-text option replaced by its length, ``<N chars>``.

    The options are those of :data:`_GIT_FREE_TEXT_OPTIONS`. Options joined in one element (``-am``) are not read.
    """
    shown: list[str] = []
    value_follows = False
    for element in argv:
        if value_follows:
            shown.append(f"<{len(element)} chars>")
            value_follows = False
        elif element in _GIT_FREE_TEXT_OPTIONS:
            shown.append(element)
            value_follows = True
        elif attached := _GIT_FREE_TEXT_ATTACHED_RE.fullmatch(element):
            shown.append(f"{attached[1]}<{len(attached[2])} chars>")
        else:
            shown.append(element)
    return shown


def _git_stream_for_log(text: str, *, shown: bool) -> str:
    """Return one output stream as ``_git`` logs it: its first characters up to the preview limit, or its length."""
    return repr(text[:RAW_RESPONSE_PREVIEW_CHARS]) if shown else f"<{len(text)} chars>"


@dataclass(frozen=True)
class _FailedKnownTask:
    """Carrier for a single confirmed task-ID attribution.

    Produced when the failing CI job log contains exactly one distinct
    ``[E<n>-F<n>-S<n>-T<n>]`` marker and the log fetch succeeded.
    """

    task_id: str


class CIResult:
    """Sentinel base class and namespace for CI classification outcomes.

    Three class-level singleton instances (``CIResult.GREEN``,
    ``CIResult.FAILED_UNKNOWN``, ``CIResult.TIMEOUT``) are defined as
    class attributes.  :attr:`FAILED_KNOWN_TASK` is the
    :class:`_FailedKnownTask` carrier class, which stores the attributed
    task ID.

    Usage::

        result = svc.wait_for_checks_and_classify(pr_url, repo_path)
        if result is CIResult.GREEN:
            ...
        elif isinstance(result, CIResult.FAILED_KNOWN_TASK):
            print(result.task_id)
        elif result is CIResult.FAILED_UNKNOWN:
            ...
        elif result is CIResult.TIMEOUT:
            ...
    """

    #: The :class:`_FailedKnownTask` carrier class.  Use
    #: ``isinstance(result, CIResult.FAILED_KNOWN_TASK)`` to test membership
    #: and ``result.task_id`` to retrieve the attributed ID.
    FAILED_KNOWN_TASK: type[_FailedKnownTask] = _FailedKnownTask

    #: Singleton sentinel: all CI checks passed (or the repo has no CI).
    GREEN: "CIResult"
    #: Singleton sentinel: checks failed but attribution is ambiguous.
    FAILED_UNKNOWN: "CIResult"
    #: Singleton sentinel: ``gh pr checks --watch`` exceeded the timeout.
    TIMEOUT: "CIResult"


# Sentinel instances assigned after class definition so that the forward
# reference ``"CIResult"`` in the ClassVar annotations resolves.
CIResult.GREEN = CIResult()
CIResult.FAILED_UNKNOWN = CIResult()
CIResult.TIMEOUT = CIResult()


# Public type alias used in method signatures.
CIResultType = CIResult | _FailedKnownTask


def _list_workflow_files(repo_path: Path | None) -> list[Path]:
    """Return every ``.github/workflows/*.y[a]ml`` file under ``repo_path``.

    Used by :meth:`GitOpsService.wait_for_checks` to disambiguate "repo
    has no CI" from "Actions has not yet enqueued the workflow" (issue
    #114). Returns an empty list when ``repo_path`` is ``None`` or the
    workflows directory is absent. The list lives here so the unit-test
    layer can monkey-patch the helper without instantiating
    ``GitOpsService``.
    """
    if repo_path is None:
        return []
    workflows_dir = repo_path / ".github" / "workflows"
    if not workflows_dir.is_dir():
        return []
    return sorted(p for p in workflows_dir.iterdir() if p.is_file() and p.suffix in {".yml", ".yaml"})


class ConflictingPRError(RuntimeError):
    """Raised when a pull request is in CONFLICTING merge state."""


class SecretHistoryRewriteError(Exception):
    """The history fold refused, or could not finish, folding a secret fix into unpushed commits (FR-11).

    The message is a fixed reason that names commits and paths only. It never carries git's own output: a
    commit hook or a conflict can print source lines, and a source line may hold the secret being removed.
    """


def _is_secret_fix_forbidden_path(path: str) -> bool:
    """Whether staging *path* would silence a finding instead of removing the secret.

    That is a gitleaks rules or ignore file at any depth, or anything under the operator-owned config directory.
    """
    return PurePosixPath(path).name in SECRET_FIX_FORBIDDEN_FILE_NAMES or path.startswith(
        SECRET_FIX_FORBIDDEN_PATH_PREFIX
    )


@dataclass(frozen=True)
class ReviewResolution:
    """Outcome of polling a PR's review state for asynchronous bot feedback.

    Used by :meth:`GitOpsService.poll_pr_review_resolution` (issue #116) to
    decide whether ``cmd_git_ops`` should merge immediately or hand control
    back to the orchestrator's executor-retry loop.

    Attributes:
        resolved: True iff the merge may proceed -- no blocking review
            decision and no unresolved comments authored by an agent in
            the configured allowlist.
        review_decision: The PR's ``reviewDecision`` field as returned by
            ``gh pr view --json``. One of ``APPROVED``,
            ``CHANGES_REQUESTED``, ``REVIEW_REQUIRED``, ``COMMENTED``, or
            empty when no decision has been recorded.
        unresolved_reviews: List of structured review records (one per
            REQUEST_CHANGES review). Each entry is a dict with keys
            ``reviewer``, ``state``, ``body``, ``submitted_at``.
        unresolved_comments: List of structured comment records (one per
            unresolved inline / review comment authored by an allowlisted
            bot). Each entry is a dict with keys ``id`` (the review comment
            id ``devbench pr-reply`` takes as its thread id), ``author``,
            ``path``, ``line``, ``body``, ``created_at``. An ``id`` of ``0`` means GitHub supplied none for
            that comment; ``devbench pr-reply`` refuses it.
        elapsed_seconds: How long the poll loop ran before exit. Useful
            for telemetry / debugging.
    """

    resolved: bool
    review_decision: str = ""
    unresolved_reviews: list[dict[str, str | int]] = field(default_factory=list)
    unresolved_comments: list[dict[str, str | int]] = field(default_factory=list)
    elapsed_seconds: float = 0.0


def _require_valid_branch_name(branch: str) -> None:
    """Raise ``ValueError`` unless *branch* matches :data:`push_broker.BRANCH_NAME_RE`.

    The pattern is the broker's, so a name accepted here is never refused there: it starts with an
    alphanumeric and allows alphanumerics, dots, hyphens, underscores and single forward slashes.
    Consecutive special characters (``//``, ``..``, ``/-``) are rejected to match git ref naming rules.
    """
    if not push_broker.BRANCH_NAME_RE.match(branch):
        raise ValueError(
            f"Invalid branch name '{branch}'. "
            "Branch names must start with an alphanumeric character and contain only "
            "alphanumerics, dots, hyphens, underscores, and forward slashes "
            "(no consecutive special characters)."
        )


@dataclass(frozen=True)
class ScanReceipt:
    """Proof that a push source passed the secret scan.

    Attributes:
        repo_path: The repository that was scanned.
        src_sha: The object the push source named when it was scanned: the commit for a branch, the
            tag object for an annotated tag. :meth:`GitOpsService._push` re-resolves each refspec
            source and requires it to equal this value, so nothing changes between check and push.
        commits: How many unpushed commits the scan covered; ``0`` when the remote already has
            everything the push would send.
    """

    repo_path: Path
    src_sha: str
    commits: int


class GitOpsService:
    """Handles git commit, push, PR creation, merging, tagging, and CI checks."""

    def __init__(self) -> None:
        self.name = "git_ops"
        self.logger = logging.getLogger(f"devbench.{self.name}")

    @staticmethod
    def _refuse_if_local_only(operation: str) -> None:
        """Raise RuntimeError when ``git_ops.local_only`` is true.

        Defense-in-depth guard for methods that touch the git ``origin``
        remote (push, fetch from origin, force-push).  Local-only mode
        should never reach these paths: ``cli._git_ops_deferred`` commits
        through :meth:`commit_local` and pushes only when the effective
        ``git_ops.push_after_commit`` is true, which it never is under
        ``local_only``.  This guard exists to protect against future
        refactors that silently re-enter a remote path.
        """
        if RUNTIME_CONFIG.git_ops.local_only:
            raise RuntimeError(
                f"{operation} is not available when git_ops.local_only is true. "
                "Local-only repos have no origin remote; remote-touching git "
                "operations must be skipped via the deferred / commit_local path."
            )

    def assert_on_branch(self, repo_path: Path, expected_branch: str) -> None:
        """Verify the working tree is checked out to ``expected_branch``.

        Fails fast with a precise diagnostic when HEAD is on a different
        branch, in detached-HEAD state, or when ``rev-parse`` itself fails.
        Called from every commit path so a drifted HEAD can never silently
        produce an orphan-branch commit.
        """
        rc, current, err = self._git(["rev-parse", "--abbrev-ref", "HEAD"], repo_path)
        if rc != 0:
            raise RuntimeError(f"git rev-parse --abbrev-ref HEAD failed in {repo_path} (exit {rc}): {err.strip()}")
        actual = current.strip()
        if actual != expected_branch:
            raise RuntimeError(
                f"Branch assertion failed in {repo_path}: expected '{expected_branch}', "
                f"HEAD is on '{actual}'. Refusing to commit on the wrong branch. "
                "Call ensure_branch() before commit_local()/commit_and_push() to switch first."
            )

    def ensure_branch(self, repo: str, repo_path: Path, branch: str) -> None:
        """Ensure the repository is on *branch*, creating it if necessary.

        Must be called before the executor agent stages any files.  Handles all
        four cases:

        1. Already on *branch*: no-op.
        2. On a different branch, tree is clean, *branch* exists locally:
           ``git checkout <branch>``.
        3. On a different branch, tree is clean, *branch* does not exist:
           ``git checkout -b <branch>``.
        4. On a different branch, tree is dirty (staged or unstaged changes):
           ``git stash`` → checkout (with or without ``-b``) → ``git stash pop``.

        A non-zero exit from ``git status --porcelain`` is a genuine git error
        and raises ``RuntimeError`` immediately (never silently treated as clean).

        When ``git_ops.local_only`` is true (config flag), case 3 skips the
        ``git fetch origin`` step entirely and creates the branch directly off
        the local default branch (``refs/heads/<default_branch>``). The repo
        has no origin remote in this mode; the YAML-configured
        ``default_branch`` is mandatory.

        Args:
            repo: GitHub repository in ``owner/name`` format.
            repo_path: Local filesystem path to the repository.
            branch: Branch name to switch to or create.  Must match ``push_broker.BRANCH_NAME_RE``.

        Raises:
            ValueError: If the repo is not in the allow-list, or the branch
                name does not match the allowed format.
            RuntimeError: If ``git status --porcelain`` exits non-zero, or any
                git command fails.
        """
        validate_repo(repo)
        _require_valid_branch_name(branch)

        _, current_branch, _ = self._git(["rev-parse", "--abbrev-ref", "HEAD"], repo_path)
        if current_branch.strip() == branch:
            self.logger.info("Already on branch %s -- no-op", branch)
            return

        rc_status, status_out, status_err = run_command(["git", "status", "--porcelain"], cwd=repo_path)
        if rc_status != 0:
            raise RuntimeError(f"git status --porcelain failed (exit {rc_status}): {status_err.strip()}")
        dirty = bool(status_out.strip())

        rc_ref, _, _ = run_command(["git", "show-ref", "--verify", f"refs/heads/{branch}"], cwd=repo_path)
        branch_exists = rc_ref == 0

        if dirty:
            self._git(["stash"], repo_path)

        if branch_exists:
            self._git(["checkout", branch], repo_path)
        elif RUNTIME_CONFIG.git_ops.local_only:
            default_branch = self._get_default_branch(repo_path, repo=repo)
            self._git(["checkout", "-b", branch, f"refs/heads/{default_branch}"], repo_path)
        else:
            self._fetch_origin(repo, repo_path)
            default_branch = self._get_default_branch(repo_path, repo=repo)
            self._git(["checkout", "-b", branch, f"origin/{default_branch}"], repo_path)

        if dirty:
            self._git(["stash", "pop"], repo_path)

        self.logger.info("Switched to branch %s in %s", branch, repo)

    def _stage_for_commit(self, repo_path: Path, manifest_files: list[str] | None, stage_all: bool) -> None:
        """Stage exactly this work unit's files, or refuse.

        ``git add -A`` stages every working-tree change, so a file another
        in-flight work unit left modified-but-unstaged is swept into this unit's
        commit under this unit's message. ``assert_staged_matches_manifest``
        cannot catch that: it reads ``git diff --cached``, which by definition
        does not see unstaged changes. The victim task then fails
        ``changes_manifest`` permanently -- the files it declared are committed
        under another unit's name, and the only remedies are an operator
        override or rewriting published history on a shared branch.

        Every path here is an explicit caller decision. There is deliberately no
        degraded mode: a caller that cannot name its scope is refused rather than
        silently given a whole-tree commit, because committing everything under
        the wrong unit's name is the unrecoverable failure while refusing to
        commit is the recoverable one.

        Args:
            repo_path: Local repo root.
            manifest_files: The unit's Changes Manifest paths. Pathspec-limited
                staging still picks up deletions and unstaged modifications of
                the unit's OWN files.
            stage_all: Explicit whole-tree staging for callers that legitimately
                have no single work-unit Manifest -- the ``git-ops-finalize``
                batch commit is the only such caller.

        Raises:
            ValueError: when both *manifest_files* and *stage_all* are supplied;
                the intent is contradictory and guessing either way is unsafe.
            RuntimeError: when neither is supplied (scope unknown), or when
                *manifest_files* contains no concrete path because every entry is
                an execution-time sentinel.
        """
        if stage_all:
            if manifest_files is not None:
                raise ValueError(
                    "commit staging: manifest_files and stage_all are mutually exclusive; "
                    "pass the Manifest to scope the commit, or stage_all=True to stage the whole tree."
                )
            self._git(["add", "-A"], repo_path)
            return
        if manifest_files is None:
            raise RuntimeError(
                "commit staging: cannot determine the work unit's scope -- no Changes Manifest was "
                "supplied and stage_all was not requested. Refusing to commit rather than staging the "
                "whole working tree, which would absorb any other in-flight work unit's changes under "
                "this unit's commit message."
            )
        concrete = [f for f in manifest_files if f and not f.startswith("<")]
        if not concrete:
            raise RuntimeError(
                "commit staging: the Changes Manifest contains no concrete file paths "
                f"(got {manifest_files!r}), so there is no pathspec to scope the commit by. "
                "Two different Manifests reach this point and they need opposite fixes. If every "
                "entry is a no-output sentinel (<verification-only>, <decision-only>, <no changes>, "
                "<no-op>), the unit produces no commit by design -- declare "
                "'## Expected Output: none' in the work unit so git-ops completes it without "
                "committing (validate-backlog rule 28, ADR-35). If the entry is "
                "<source-drift-fix-targets-determined-at-execution>, the paths are meant to be "
                "enumerated at execution time -- resolve it to real paths via a manifest amendment "
                "before committing."
            )
        to_add = self._exclude_already_staged_deletions(repo_path, concrete)
        if not to_add:
            return
        self._git(["add", "--", *to_add], repo_path)

    def _exclude_already_staged_deletions(self, repo_path: Path, concrete: list[str]) -> list[str]:
        """Drop Manifest paths the executor already `git rm`'d from the add pathspec (db-310).

        On git 2.55.0, once a Manifest delete-row path is removed from the
        index via ``git rm``, the file no longer exists in the worktree, so
        re-adding it with a plain pathspec (``git add -- <path>``) dies with
        ``fatal: pathspec '<path>' did not match any files`` (exit 128) even
        though the deletion is already correctly staged. A path is safe to
        drop iff it is BOTH already staged as a deletion (``git diff --cached
        --diff-filter=D``) AND absent from the worktree -- a ``git rm``'d-then
        -recreated path stays in the pathspec so its new content is picked
        up, and a bogus, never-existed path stays in the pathspec too, so
        ``git add`` still fails fast on it.
        """
        _, deletions_out, _ = self._git(["diff", "--cached", "--name-only", "--diff-filter=D"], repo_path)
        staged_deletions = {line for line in deletions_out.splitlines() if line}
        return [f for f in concrete if not (f in staged_deletions and not (repo_path / f).exists())]

    def _require_verified_tree(self, repo: str, repo_path: Path) -> None:
        """Refuse to go on unless the staged tree has a passing full-tier record, when verification is on for *repo*.

        Called with the files staged and before anything is committed or pushed. With verification not enabled for
        *repo* it returns before any git command. See :func:`devbench.verification.commit_check.require_verified_tree`.

        Raises:
            VerificationRefusal: Verification is enabled for *repo* and the staged tree has no passing record.
        """
        require_verified_tree(
            repo,
            repo_path,
            runtime_config=RUNTIME_CONFIG,
            workspace_root=WORKSPACE_ROOT,
            backlog_root=BACKLOG_ROOT,
            backlog_index=BACKLOG_INDEX,
            log_file=_resolve_log_file,
            default_timeout_seconds=TEST_TIMEOUT,
        )

    def commit_and_push(
        self,
        repo: str,
        repo_path: Path,
        branch: str,
        message: str,
        *,
        manifest_files: list[str] | None = None,
        stage_all: bool = False,
    ) -> None:
        """Validate inputs, stage all changes, commit, and push.

        Assumes the repository is already on the correct branch -- call
        :meth:`ensure_branch` before the executor agent stages files.

        This method is idempotent: it is safe to call on restart after a partial run.

        Full operation sequence:

        1. Validate *repo* against the allow-list (``validate_repo``).
        2. Validate *branch* format against ``push_broker.BRANCH_NAME_RE`` (allowlist pattern that
           rejects consecutive special characters per git ref naming rules).
        3. Stage the unit's Manifest paths (or the whole tree when ``stage_all``).
        3a. With verification enabled for *repo*, require a passing full-tier record for the staged tree.
        4. ``git status --porcelain`` -- check whether anything was staged.

           - If the output is **non-empty**: proceed to commit and push (steps 5-6).
           - If the output is **empty** (nothing to commit): the working tree is
             already clean, meaning a prior run completed the commit.  Skip the
             commit and evaluate whether a push is still needed:

             - Remote branch absent (``origin/<branch>`` does not exist): push.
             - Remote branch present but local HEAD differs from remote HEAD: push
               (prior run committed but push failed).
             - Remote branch present and local HEAD matches remote HEAD: skip push
               and return.  The desired state is fully achieved.

        5. Scan the staged changes for secrets (:meth:`_refuse_staged_secrets`),
           then ``git commit -m <message>`` -- commit staged changes (skipped when clean).
        6. :meth:`push_branch` -- scan what the push would upload, then push to the
           remote (skipped when remote is already up to date).

        All git commands are executed via :meth:`_git`, which invokes subprocess
        with a list argument (never ``shell=True``), eliminating shell injection risk.
        No push runs except through :meth:`push_branch`.

        Args:
            repo: GitHub repository in ``owner/name`` format.
            repo_path: Local filesystem path to the repository.
            branch: The branch name the repository is already on (set up by
                :meth:`ensure_branch` before the executor runs).  Used for
                validation, remote state detection, and push target.  Must match
                ``push_broker.BRANCH_NAME_RE``: starts with an alphanumeric character; subsequent
                characters are alphanumerics, underscores, or a single separator
                (``.``, ``-``, or ``/``) followed by an alphanumeric/underscore.
            message: Commit message.

        Raises:
            ValueError: If the repo is not in the allow-list, or the branch name
                does not match the allowed format.
            RuntimeError: If any git command fails, or if ``git_ops.local_only``
                is true (use :meth:`commit_local` for local-only repos).
            SecretFindings: If the staged changes or the commits to push hold a secret.
            SecretScanProblem: If the scanner is unavailable or its result cannot be trusted.
            VerificationRefusal: If verification is on for *repo* and the staged tree has no passing record.
        """
        self._refuse_if_local_only("commit_and_push")
        validate_repo(repo)
        _require_valid_branch_name(branch)

        # Refuse to commit if HEAD has drifted off the expected branch (e.g.
        # leftover detached-HEAD state from a previous task). Prevents the
        # orphan-branch class of bug where a commit lands on backlog/<id>
        # instead of the configured single_branch.
        self.assert_on_branch(repo_path, branch)
        self._stage_for_commit(repo_path, manifest_files, stage_all)
        self._require_verified_tree(repo, repo_path)

        _, status_out, _ = self._git(["status", "--porcelain"], repo_path)
        if not status_out.strip():
            self.logger.info("Nothing to commit on branch %s -- checking remote state", branch)
            rc, _, _ = run_command(["git", "rev-parse", "--verify", f"origin/{branch}"], cwd=repo_path)
            if rc != 0:
                self.logger.info("Remote branch origin/%s does not exist -- pushing", branch)
                self.push_branch(repo, repo_path, branch)
            else:
                _, local_sha, _ = self._git(["rev-parse", "HEAD"], repo_path)
                _, remote_sha, _ = self._git(["rev-parse", f"origin/{branch}"], repo_path)
                if local_sha.strip() != remote_sha.strip():
                    self.logger.info("Local branch %s is ahead of origin -- pushing", branch)
                    self.push_branch(repo, repo_path, branch)
                else:
                    self.logger.info("Branch %s already up to date with origin -- skipping push", branch)
            return

        self._refuse_staged_secrets(repo_path)
        self._git(["commit", "-m", message], repo_path)
        self.push_branch(repo, repo_path, branch)
        self.logger.info("Committed and pushed to %s on %s", branch, repo)

    def push_branch(self, repo: str, repo_path: Path, branch: str) -> None:
        """Scan *branch* for secrets, then push it to the remote through the broker.

        The one place a branch is pushed (FR-1 steps 1 to 3): refuse under ``git_ops.local_only``,
        validate the repo and the branch name, :meth:`scan_before_push`, then :meth:`_push` with the
        receipt. A plain ``branch`` push: never a force, a lease, ``--mirror``, ``--all`` or ``--tags``.

        Raises:
            ValueError: If the repo is not in the allow-list or the branch name is invalid.
            RuntimeError: If ``git_ops.local_only`` is true, or a git command fails.
            SecretFindings: If the commits to push hold a secret.
            SecretScanProblem: If the scanner is unavailable or its result cannot be trusted.
        """
        self._refuse_if_local_only("push_branch")
        validate_repo(repo)
        _require_valid_branch_name(branch)
        receipt = self.scan_before_push(repo, repo_path, branch)
        self._push(repo, "branch", branch, receipt)

    def mirror_checkpoints(
        self,
        repo: str,
        repo_path: Path,
        unit_ids: Sequence[str],
        *,
        timeout: int = CHECKPOINT_PUSH_TIMEOUT_SECONDS,
    ) -> None:
        """Ask the broker to scan and mirror the checkpoint refs of *unit_ids* to the remote.

        The caller has already written the refs with :func:`~devbench.git_quarantine.checkpoint_work_for`, so every
        id points at the same snapshot. The steps, in this order: refuse under ``git_ops.local_only``, validate the
        repo and every id, require that *repo_path* is the configured checkout of *repo*, read the snapshot of the
        first id, then make one broker call under a deadline. The broker fetches the refs from its own checkout,
        checks that each one holds the snapshot, scans it and pushes ``<snapshot>:<ref>`` for each id to the
        checkpoint namespace and nowhere else. This method builds no refspec and runs no git push: a client-side push
        would be a second way to the remote, which the broker exists to prevent.

        *timeout* bounds the one broker call. It does not cover the snapshot, and when it runs out the broker may
        still finish a push that this method has stopped waiting for; that push is harmless, because it is
        idempotent.

        Raises:
            RuntimeError: Under ``local_only``; *repo_path* is not the checkout of *repo*; the first id has no ref;
                the call outlasts *timeout*; or git or the broker fails.
            ValueError: *repo* is not in the allow-list, no id is given, or an id is not a valid ref component.
            BrokerError: The broker refused the request or could not be reached.
            SecretFindings: The snapshot, or an unpushed commit below it, holds a secret; nothing was pushed.
            SecretScanProblem: The scanner is unavailable or its result cannot be trusted; nothing was pushed.
        """
        self._refuse_if_local_only("mirror_checkpoints")
        validate_repo(repo)
        ids = list(unit_ids)
        if not ids:
            raise ValueError("mirror_checkpoints needs at least one unit id")
        for unit_id in ids:
            checkpoint_ref(unit_id)
        owner = self._canonical_repo_for(repo_path)
        if owner != repo:
            raise RuntimeError(
                f"{repo_path} is the checkout of {owner}, not of {repo}; the broker names repositories, never paths"
            )
        snapshot_sha = find_checkpoint(repo_path, ids[0])
        if snapshot_sha is None:
            raise RuntimeError(
                f"no checkpoint ref for {ids[0]!r} in {repo_path}; take the snapshot before mirroring it"
            )
        client = push_broker.client()
        self._call_within(timeout, lambda: client.mirror_checkpoints(repo, ids, snapshot_sha))

    def delete_remote_checkpoint(
        self,
        repo: str,
        repo_path: Path,
        unit_id: str,
        *,
        timeout: int = CHECKPOINT_PUSH_TIMEOUT_SECONDS,
    ) -> None:
        """Ask the broker to delete the checkpoint ref of *unit_id* from the remote, and nothing else.

        The steps, in this order: refuse under ``git_ops.local_only``, validate the repo and the id, require that
        *repo_path* is the configured checkout of *repo*, then delete the one ref through :meth:`_git`, which routes
        the exact delete form to the broker. A delete uploads no objects, so there is no secret scan and no
        :meth:`_push`; only ``refs/devbench/checkpoint/<unit_id>`` is removed, and the local ref is never touched.
        A ref that is not on the remote is not a failure.

        *timeout* bounds the one broker call. When it runs out the broker may still finish a delete that this method
        has stopped waiting for; that delete is harmless, because it is idempotent.

        Raises:
            RuntimeError: Under ``local_only``; *repo_path* is not the checkout of *repo*; the call outlasts
                *timeout*; or git or the broker fails.
            ValueError: *repo* is not in the allow-list, or *unit_id* is not a valid ref component.
            BrokerError: The broker refused the request or could not be reached.
        """
        self._refuse_if_local_only("delete_remote_checkpoint")
        validate_repo(repo)
        checkpoint_ref(unit_id)
        owner = self._canonical_repo_for(repo_path)
        if owner != repo:
            raise RuntimeError(
                f"{repo_path} is the checkout of {owner}, not of {repo}; the broker names repositories, never paths"
            )
        self._git(["push", "origin", "--delete", checkpoint_ref(unit_id)], repo_path, timeout=timeout)

    @staticmethod
    def _call_within(timeout: int, call: Callable[[], None], *, operation: str = "mirror") -> None:
        """Run *call* in a daemon thread and wait at most *timeout* seconds for it.

        An exception the call raises is raised again, unchanged, in the caller. When the call is still running after
        *timeout* the caller gets a ``RuntimeError`` and the thread is abandoned. A daemon thread, and not an
        executor, because an executor's threads are joined when the interpreter exits and would hold a stop handler
        open for as long as the broker takes.

        *operation* names what is bounded in the deadline text: ``mirror`` (the default) or ``delete``.
        """
        failures: list[BaseException] = []

        def run() -> None:
            try:
                call()
            except BaseException as exc:
                failures.append(exc)

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(timeout)
        if worker.is_alive():
            raise RuntimeError(
                f"checkpoint {operation} did not finish within {timeout} s; the broker may still complete the push"
            )
        if failures:
            raise failures[0]

    def commit_local(
        self,
        repo: str,
        repo_path: Path,
        branch: str,
        message: str,
        *,
        manifest_files: list[str] | None = None,
        stage_all: bool = False,
    ) -> None:
        """Stage and commit locally without pushing.

        Used in single-branch / defer-PR mode.  Commits are accumulated
        on the branch.  The caller decides about the push:
        ``cli._git_ops_deferred`` pushes through :meth:`push_branch` unless
        ``git_ops.push_after_commit`` is false, and ``git-ops-finalize``
        pushes anything the remote still lacks.

        Args:
            repo: GitHub repository in ``owner/name`` format.
            repo_path: Local filesystem path to the repository.
            branch: Branch name (must already be checked out).
            message: Commit message.

        Raises:
            ValueError: If the repo is not in the allow-list or branch is invalid.
            RuntimeError: If any git command fails.
            SecretFindings: If the staged changes hold a secret (nothing is committed).
            SecretScanProblem: If the scanner is unavailable or its result cannot be trusted.
            VerificationRefusal: If verification is on for *repo* and the staged tree has no passing record.
        """
        validate_repo(repo)
        _require_valid_branch_name(branch)

        # Same orphan-branch protection as commit_and_push -- refuse to
        # commit when HEAD has drifted off the expected branch.
        self.assert_on_branch(repo_path, branch)
        self._stage_for_commit(repo_path, manifest_files, stage_all)
        self._require_verified_tree(repo, repo_path)

        _, status_out, _ = self._git(["status", "--porcelain"], repo_path)
        if not status_out.strip():
            self.logger.info("Nothing to commit on branch %s -- skipping", branch)
            return

        self._refuse_staged_secrets(repo_path)
        self._git(["commit", "-m", message], repo_path)
        self.logger.info("Committed locally to %s on %s", branch, repo)

    def find_open_pr(self, repo: str, branch: str) -> str | None:
        """Return the URL of an open PR on ``branch``, or ``None`` if none exists.

        Issue #129: ``create_pr`` is invoked a second time on a branch when the
        executor refactors after REVIEW_PASS or when ``pr_review_resolution``
        pushes a fix commit. Calling ``gh pr create`` twice raises
        ``RuntimeError`` and surfaces as a hard failure. ``cmd_git_ops`` calls
        this helper first so a pre-existing open PR is reused instead.
        """
        validate_repo(repo)
        rc, stdout, _ = self._gh("find_open_pr", repo, branch=branch)
        if rc != 0:
            return None
        try:
            entries = json.loads(stdout) if stdout.strip() else []
        except json.JSONDecodeError:
            return None
        if not entries:
            return None
        url = entries[0].get("url")
        return url if isinstance(url, str) and url else None

    def create_pr(self, repo: str, branch: str, title: str, body: str) -> str:
        """Create a pull request and return its URL.

        If an open PR already exists on ``branch``, returns that PR's URL
        instead of failing -- a second git-ops invocation on a branch (after
        a REFACTOR cycle, a ``pr_review_resolution`` fix push, or a CI-retry
        replay) must reuse the existing PR rather than treating the duplicate
        ``gh pr create`` as a fatal error (issue #129).

        Args:
            repo: GitHub repository in ``owner/name`` format.
            branch: Source branch for the PR.
            title: PR title.
            body: PR body/description.

        Returns:
            The URL of the (newly-created or pre-existing) pull request.

        The title and body are the only free text devbench sends to the GitHub API, so they are
        scanned for secrets before ``gh pr create`` runs. Reusing an open PR sends no text and
        needs no scan.

        Raises:
            ValueError: If the repo is not in the allow-list.
            RuntimeError: If the ``gh`` command fails AND no pre-existing PR
                          covers the failure case.
            SecretFindings: If the title or body holds a secret (``source="pr-text"``).
            SecretScanProblem: If the scanner is unavailable or its result cannot be trusted.
        """
        validate_repo(repo)

        existing_url = self.find_open_pr(repo, branch)
        if existing_url:
            self.logger.info(
                "Open PR already exists on %s for branch %s; reusing %s",
                repo,
                branch,
                existing_url,
            )
            return existing_url

        findings = secret_scan.scan_text(f"{title}\n\n{body}", source=secret_scan.SOURCE_PR_TEXT)
        if findings:
            raise secret_scan.SecretFindings(findings, secret_scan.SOURCE_PR_TEXT)

        base_branch = get_configured_default_branch(repo, RUNTIME_CONFIG)
        optional: dict[str, Any] = {"base": base_branch} if base_branch else {}
        rc, stdout, stderr = self._gh("create_pr", repo, branch=branch, title=title, body=body, **optional)
        if rc != 0:
            raise RuntimeError(f"Failed to create PR on {repo}: {stderr.strip()}")

        pr_url = stdout.strip()
        self.logger.info("Created PR: %s", pr_url)
        return pr_url

    def merge_pr(self, repo: str, pr_number: int) -> None:
        """Merge a pull request using the effective merge strategy for *repo*.

        The strategy is resolved by :func:`devbench.config.resolve_merge_strategy`
        with precedence ``DEVBENCH_MERGE_STRATEGY`` env > per-repo
        ``repos.<org/repo>.merge_strategy`` > top-level ``merge_strategy`` >
        ``"squash"``.

        Args:
            repo: GitHub repository in ``owner/name`` format.
            pr_number: The PR number to merge.

        Raises:
            ValueError: If the repo is not in the allow-list.
            RuntimeError: If the ``gh`` command fails.
        """
        validate_repo(repo)

        strategy = resolve_merge_strategy(repo)
        rc, _, stderr = self._gh("merge_pr", repo, pr=pr_number, strategy=strategy.value)
        if rc != 0:
            if "CONFLICTING" in stderr:
                raise ConflictingPRError(f"PR #{pr_number} on {repo} is in CONFLICTING state: {stderr.strip()}")
            raise RuntimeError(f"Failed to merge PR #{pr_number} on {repo}: {stderr.strip()}")
        self.logger.info("Merged PR #%d on %s using %s", pr_number, repo, strategy.value)

    def create_tag(self, repo: str, repo_path: Path, tag: str, message: str) -> None:
        """Create an annotated git tag and push it to the remote.

        The annotation message is scanned before the tag exists, and the tag (with the commits it
        would upload) is scanned before it is pushed.

        Args:
            repo: GitHub repository in ``owner/name`` format.
            repo_path: Local filesystem path to the repository.
            tag: Tag name (e.g. ``v1.2.3``).
            message: Tag annotation message.

        Raises:
            ValueError: If the repo is not in the allow-list.
            RuntimeError: If any git command fails, or if ``git_ops.local_only``
                is true (tags require an origin remote to push to).
            SecretFindings: If the message or the commits the tag uploads hold a secret.
            SecretScanProblem: If the scanner is unavailable or its result cannot be trusted.
        """
        self._refuse_if_local_only("create_tag")
        validate_repo(repo)

        findings = secret_scan.scan_text(message, source=secret_scan.SOURCE_COMMIT_MESSAGE)
        if findings:
            raise secret_scan.SecretFindings(findings, secret_scan.SOURCE_COMMIT_MESSAGE)
        self._git(["tag", "-a", tag, "-m", message], repo_path)
        receipt = self.scan_before_push(repo, repo_path, tag)
        self._push(repo, "tag", tag, receipt)
        self.logger.info("Created and pushed tag %s on %s", tag, repo)

    def wait_for_checks(
        self,
        repo: str,
        pr_number: int,
        timeout: int | None = None,
        *,
        repo_path: Path | None = None,
    ) -> bool:
        """Wait for all CI checks on a PR to complete.

        Uses ``gh pr checks --watch`` with a timeout as the blocking wait.
        ``rc == 0`` from that call is NOT sufficient to declare green
        (db-328): on a many-job repo, ``gh pr checks --watch`` can return
        success after an early subset of check-runs completes while later
        jobs are still queued. Once the watch call returns ``rc == 0``, the
        verdict is gated on a head-SHA-pinned, stability-confirmed quorum
        (:meth:`_confirm_check_quorum`, FR-15): the PR head SHA is resolved
        via ``gh pr view <n> --json headRefOid``, then
        ``gh api repos/<repo>/commits/<sha>/check-runs --paginate`` is polled
        until at least one check-run is present, every check-run is
        ``completed``, every conclusion is in
        ``{success, neutral, skipped}``, and the check-run id set is
        unchanged across :data:`CHECK_QUORUM_STABLE_POLLS` consecutive
        polls (a check-run that first appears mid-poll resets stability).
        Local workflow-file count is explicitly never used as a quorum --
        ``on:``/path filters skip files and files fan out to a variable
        number of jobs.

        When ``gh`` returns ``"no checks reported"``, disambiguates between
        "repo legitimately has no CI" and "GitHub Actions has not yet
        enqueued the workflow" (issue #114) by checking the local
        ``<repo>/.github/workflows/`` directory:

        - Zero workflow files -> repo has no CI -> pass.
        - One or more workflow files -> race condition -> retry up to
          :data:`CHECK_REGISTRATION_RETRIES` times, sleeping
          :data:`CHECK_REGISTRATION_DELAY_SECONDS` between attempts.
          Fail-fast on retry exhaustion (no warn-and-pass: CLAUDE.md
          forbids fallbacks; if CI cannot be confirmed, refuse the merge).

        Args:
            repo: GitHub repository in ``owner/name`` format.
            pr_number: The PR number to watch.
            timeout: Maximum seconds to wait per ``gh pr checks`` call, and
                the budget given to the head-SHA quorum poll. Defaults to
                config value.
            repo_path: Local filesystem path to the repository. Required
                for the workflow-file disambiguation; ``None`` falls
                back to assuming the repo has no CI (legacy behaviour
                for callers that have not been migrated to pass it).

        Returns:
            ``True`` if all checks passed and the head-SHA quorum stabilized
            green, or if the repo legitimately has no CI configured.
            ``False`` if any check-run's conclusion failed, if the
            workflow-registration race exhausted its retries, or if the
            check-run quorum never stabilized within the timeout (refuse
            to merge).

        Raises:
            ValueError: If the repo is not in the allow-list.
        """
        validate_repo(repo)

        effective_timeout = timeout if timeout is not None else GITHUB_CHECK_TIMEOUT_SECONDS

        # Total attempts = retries + 1 (the first call is attempt 0; on
        # "no checks reported" the loop sleeps and retries up to
        # CHECK_REGISTRATION_RETRIES additional times). On exhaustion the
        # post-loop block emits the canonical refuse-to-merge error.
        workflow_files: list[Path] = []
        for attempt in range(CHECK_REGISTRATION_RETRIES + 1):
            rc, stdout, stderr = self._gh("pr_checks_watch", repo, timeout=effective_timeout, pr=pr_number)
            if rc == 0:
                return self._confirm_check_quorum(repo, pr_number, effective_timeout)
            if "no checks reported" not in stderr:
                self.logger.warning(
                    "Checks did not pass for PR #%d on %s: %s",
                    pr_number,
                    repo,
                    stderr.strip(),
                )
                return False
            workflow_files = _list_workflow_files(repo_path)
            if not workflow_files:
                self.logger.warning(
                    "No CI checks configured for PR #%d on %s -- treating as pass",
                    pr_number,
                    repo,
                )
                return True
            if attempt == CHECK_REGISTRATION_RETRIES:
                # Final attempt: skip the sleep; fall through to the
                # retry-exhausted block below.
                break
            self.logger.info(
                "PR #%d on %s: workflow files exist (%d) but `gh pr checks` "
                "returned 'no checks reported' on attempt %d/%d -- retrying after %ds",
                pr_number,
                repo,
                len(workflow_files),
                attempt + 1,
                CHECK_REGISTRATION_RETRIES + 1,
                CHECK_REGISTRATION_DELAY_SECONDS,
            )
            time.sleep(CHECK_REGISTRATION_DELAY_SECONDS)
        elapsed = CHECK_REGISTRATION_RETRIES * CHECK_REGISTRATION_DELAY_SECONDS
        self.logger.warning(
            "wait_for_checks gave up on PR #%d in %s after %ds: workflow files "
            "%s exist locally but `gh pr checks` keeps reporting 'no checks "
            "reported'. Refusing to merge. Investigate the GitHub Actions queue "
            "or the workflow's `on:` triggers.",
            pr_number,
            repo,
            elapsed,
            [str(p.relative_to(repo_path)) if repo_path else str(p) for p in workflow_files],
        )
        return False

    def _resolve_pr_head_sha(self, repo: str, pr_number: int) -> str:
        """Resolve the current head commit SHA of *pr_number* via ``gh pr view``.

        Used by :meth:`_confirm_check_quorum` (db-328 / FR-15) to pin the
        check-run quorum to the exact commit ``gh pr checks --watch`` just
        confirmed, rather than trusting an ambient local workflow-file
        count. Raises ``RuntimeError`` on any ``gh`` failure or malformed
        response -- a head SHA that cannot be resolved must never be
        swallowed into a green verdict.
        """
        rc, stdout, stderr = self._gh("pr_head_sha", repo, pr=pr_number)
        if rc != 0:
            raise RuntimeError(
                f"wait_for_checks: failed to resolve head SHA for PR #{pr_number} on {repo}: {stderr.strip()}"
            )
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"wait_for_checks: malformed 'gh pr view --json headRefOid' response for "
                f"PR #{pr_number} on {repo}: {stdout.strip()}"
            ) from exc
        head_sha = str(payload.get("headRefOid") or "") if isinstance(payload, dict) else ""
        if not head_sha:
            raise RuntimeError(f"wait_for_checks: empty headRefOid for PR #{pr_number} on {repo}")
        return head_sha

    def _confirm_check_quorum(
        self,
        repo: str,
        pr_number: int,
        timeout: int,
    ) -> bool:
        """Gate the ``gh pr checks --watch`` rc==0 verdict on a stable, head-SHA-pinned quorum.

        db-328 / FR-15 (OD-2=a). Resolves the PR head SHA, then polls
        ``gh api repos/<repo>/commits/<sha>/check-runs --paginate`` until:

        - at least one check-run is present,
        - every check-run's ``status`` is ``completed``,
        - every ``conclusion`` is in :data:`_GOOD_CHECK_CONCLUSIONS`, and
        - the set of check-run ids is unchanged across
          :data:`CHECK_QUORUM_STABLE_POLLS` consecutive polls (a check-run
          that first appears mid-poll resets the stability counter).

        A queued/in_progress check-run keeps polling. Any completed
        check-run with a failing conclusion returns ``False`` immediately.
        On timeout, logs the verbatim FR-15 refuse-to-merge string and
        returns ``False``. This is an active readiness poll bounded by
        *timeout*, not a sleep-based synchronization primitive.
        """
        head_sha = self._resolve_pr_head_sha(repo, pr_number)

        start = time.monotonic()
        deadline = start + max(0, int(timeout))
        previous_ids: frozenset[str] | None = None
        stable_polls = 0
        poll_count = 0
        last_run_count = 0
        last_pending_count = 0

        while True:
            poll_count += 1
            rc, stdout, stderr = self._gh("check_runs", repo, sha=head_sha)
            if rc != 0:
                raise RuntimeError(
                    f"wait_for_checks: failed to query check-runs for PR #{pr_number} on {repo} "
                    f"at head {head_sha}: {stderr.strip()}"
                )
            try:
                payload = json.loads(stdout)
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    f"wait_for_checks: malformed check-runs JSON for PR #{pr_number} on {repo} "
                    f"at head {head_sha}: {stdout.strip()}"
                ) from exc
            raw_runs = payload.get("check_runs") if isinstance(payload, dict) else None
            runs = [r for r in raw_runs if isinstance(r, dict)] if isinstance(raw_runs, list) else []

            last_run_count = len(runs)
            pending = [r for r in runs if r.get("status") != "completed"]
            last_pending_count = len(pending)
            failing = [
                r for r in runs if r.get("status") == "completed" and r.get("conclusion") not in _GOOD_CHECK_CONCLUSIONS
            ]
            if failing:
                self.logger.warning(
                    "wait_for_checks: PR #%d on %s: check-run %r failed at head %s (conclusion=%s)",
                    pr_number,
                    repo,
                    failing[0].get("name"),
                    head_sha,
                    failing[0].get("conclusion"),
                )
                return False

            current_ids = frozenset(str(r.get("id")) for r in runs)
            if runs and current_ids == previous_ids:
                stable_polls += 1
            else:
                stable_polls = 1
            previous_ids = current_ids

            is_complete = bool(runs) and not pending
            if is_complete and stable_polls >= CHECK_QUORUM_STABLE_POLLS:
                self.logger.info(
                    "wait_for_checks: PR #%d on %s: check quorum stable at head %s (%d check-runs, %d polls)",
                    pr_number,
                    repo,
                    head_sha,
                    last_run_count,
                    poll_count,
                )
                return True

            now = time.monotonic()
            if now >= deadline:
                elapsed = now - start
                self.logger.warning(
                    "wait_for_checks: PR #%d on %s: check set never stabilized at head %s within "
                    "%ds (%d check-runs, %d still pending across the last %d polls). Refusing to "
                    "merge. Inspect: gh api repos/%s/commits/%s/check-runs.",
                    pr_number,
                    repo,
                    head_sha,
                    round(elapsed),
                    last_run_count,
                    last_pending_count,
                    poll_count,
                    repo,
                    head_sha,
                )
                return False

            time.sleep(max(0, int(CHECK_QUORUM_POLL_INTERVAL_SECONDS)))

    def wait_for_checks_and_classify(
        self,
        pr_url: str,
        repo_path: Path,
        timeout: int | None = None,
    ) -> CIResultType:
        """Wait for CI checks and classify the outcome as a :class:`CIResult`.

        Wraps :meth:`wait_for_checks` and, on failure, performs
        failure-attribution by:

        1. Calling ``gh pr checks --json name,state,link`` to locate the
           URL of the first failing job.
        2. Extracting the run ID from the job URL.
        3. Fetching the run log via ``gh run view <run_id> --log-failed``.
        4. Scanning the log for ``[E<n>-F<n>-S<n>-T<n>]`` task-ID markers.

        Returns:
            :attr:`CIResult.GREEN`
                All checks passed (or the repo has no CI configured).
            :class:`CIResult.FAILED_KNOWN_TASK` ``(task_id)``
                The log contains exactly one distinct task-ID marker.
            :attr:`CIResult.FAILED_UNKNOWN`
                Checks failed but attribution is ambiguous (no marker,
                multiple distinct markers, or the log fetch failed).
            :attr:`CIResult.TIMEOUT`
                ``gh pr checks --watch`` raised
                :class:`subprocess.TimeoutExpired`.

        Args:
            pr_url: Full GitHub PR URL, e.g.
                ``https://github.com/owner/repo/pull/42``.
            repo_path: Local filesystem path to the repository.
            timeout: Maximum seconds to wait per ``gh pr checks`` call.
                Defaults to the configured value.
        """
        # Parse owner/repo and PR number from the URL.
        # Expected shape: https://github.com/<owner>/<repo>/pull/<number>
        parts = pr_url.rstrip("/").split("/")
        pr_number = int(parts[-1])
        repo = f"{parts[-4]}/{parts[-3]}"

        # Phase 1: wait for checks.
        try:
            checks_passed = self.wait_for_checks(repo, pr_number, timeout, repo_path=repo_path)
        except subprocess.TimeoutExpired:
            self.logger.warning(
                "wait_for_checks_and_classify: gh pr checks --watch timed out for %s",
                pr_url,
            )
            return CIResult.TIMEOUT

        if checks_passed:
            return CIResult.GREEN

        # Phase 2: attribute the failure.
        return self._classify_ci_failure(repo, pr_number)

    def _classify_ci_failure(
        self,
        repo: str,
        pr_number: int,
    ) -> CIResultType:
        """Perform failure attribution and return the appropriate CIResult.

        Called internally by :meth:`wait_for_checks_and_classify` when
        :meth:`wait_for_checks` returns False.  Returns
        :attr:`CIResult.FAILED_KNOWN_TASK` when exactly one distinct task
        marker is found in the failing job log; :attr:`CIResult.FAILED_UNKNOWN`
        otherwise.
        """
        run_id = self._find_failing_run_id_from_checks(repo, pr_number)
        if run_id is None:
            return CIResult.FAILED_UNKNOWN

        log_text = self._fetch_failing_run_log(repo, run_id)
        if not log_text:
            return CIResult.FAILED_UNKNOWN

        distinct_ids = _extract_distinct_task_ids(log_text)
        if len(distinct_ids) == 1:
            return CIResult.FAILED_KNOWN_TASK(distinct_ids[0])

        return CIResult.FAILED_UNKNOWN

    def _find_failing_run_id_from_checks(
        self,
        repo: str,
        pr_number: int,
    ) -> str | None:
        """Return the run ID for the first failing check on *pr_number*.

        Returns ``None`` when no failing check is found, the ``gh`` command
        fails, the JSON is malformed, or the job link does not contain a run ID.
        """
        rc, stdout, _ = self._gh("pr_checks_json", repo, pr=pr_number)
        if rc != 0 or not stdout.strip():
            return None
        try:
            checks = json.loads(stdout)
        except json.JSONDecodeError:
            return None

        job_link = _first_failing_job_link(checks, _FAILING_CHECK_STATES)
        if not job_link:
            return None

        run_match = re.search(r"/actions/runs/(\d+)", job_link)
        return run_match.group(1) if run_match else None

    def _fetch_failing_run_log(
        self,
        repo: str,
        run_id: str,
    ) -> str:
        """Fetch the failing run log for *run_id*.

        Returns the log text, or the empty string when the ``gh`` command
        fails or the response is blank.
        """
        rc_log, log_text, _ = self._gh("run_log_failed", repo, run_id=run_id)
        if rc_log != 0 or not log_text.strip():
            return ""
        return log_text

    def get_latest_failing_run_id(
        self,
        repo: str,
        pr_number: int,
    ) -> str | None:
        """Return the run ID of the most recent failing CI run for *pr_number*.

        Walks ``gh pr checks <num> --json name,state,link`` looking for the
        first FAILURE / TIMED_OUT / CANCELLED check, then extracts the run
        ID from its check-runs URL. Returns ``None`` when:

        - No failing check is reported (caller should treat as "no run to
          fetch" and skip the log fetch step entirely).
        - ``gh`` exits non-zero or returns a JSON shape we cannot parse.

        Used by :func:`devbench.cli._emit_ci_failure_feedback` (issue #115).
        """
        validate_repo(repo)
        rc, stdout, _ = self._gh("pr_checks_json", repo, pr=pr_number)
        if rc != 0 or not stdout.strip():
            return None
        try:
            import json as _json

            checks = _json.loads(stdout)
        except _json.JSONDecodeError:
            return None
        for check in checks if isinstance(checks, list) else []:
            if not isinstance(check, dict):
                continue
            if check.get("state") in _FAILING_CHECK_STATES:
                link = check.get("link") or ""
                # ``link`` shape: https://github.com/<org>/<repo>/actions/runs/<id>/job/<job-id>
                # Extract the run ID -- the segment after ``runs/``.
                match = re.search(r"/actions/runs/(\d+)", str(link))
                if match:
                    return match.group(1)
        return None

    def fetch_run_log(
        self,
        repo: str,
        run_id: str,
        max_bytes: int,
    ) -> str:
        """Return the trimmed log for a failing GitHub Actions run.

        Calls ``gh run view <run_id> --log-failed`` and trims the result to
        the trailing ``max_bytes`` so the feedback payload stays bounded.
        The trimmed-from-tail bias is intentional: failing log lines are
        almost always at the end (test failures, lint findings, build
        errors). Returns the empty string on subprocess failure -- the
        caller falls back to a generic feedback message.
        """
        validate_repo(repo)
        rc, stdout, _ = self._gh("run_log_failed", repo, run_id=str(run_id))
        if rc != 0:
            return ""
        if max_bytes <= 0 or len(stdout) <= max_bytes:
            return stdout
        # Tail-bias trim: keep the last ``max_bytes`` of the log.
        return stdout[-max_bytes:]

    def poll_pr_review_resolution(
        self,
        repo: str,
        pr_number: int,
        *,
        agents: tuple[str, ...] | list[str] = (),
        decision_blocks: bool = True,
        settle_seconds: int = 60,
        poll_interval: int = 5,
    ) -> ReviewResolution:
        """Poll for asynchronous PR review feedback before merging (issue #116).

        Calls ``gh pr view`` and ``gh api`` repeatedly within ``settle_seconds``,
        exiting early as soon as a blocking signal appears. A blocking signal
        is either:

        - ``reviewDecision == "CHANGES_REQUESTED"`` (when *decision_blocks* is True), or
        - one or more unresolved comments / reviews authored by a login in *agents*.

        Returns a ``ReviewResolution`` describing what was found. When the
        settle window elapses with no signal, returns ``resolved=True``.
        """
        validate_repo(repo)
        agents_set = {a.strip() for a in agents if a.strip()}
        deadline = time.monotonic() + max(0, int(settle_seconds))
        elapsed = 0.0
        review_decision = ""
        unresolved_reviews: list[dict[str, str | int]] = []
        unresolved_comments: list[dict[str, str | int]] = []
        while True:
            review_decision, reviews, comments = self._fetch_pr_review_state(repo, pr_number)
            unresolved_reviews = self._select_unresolved_reviews(reviews, agents_set, decision_blocks, review_decision)
            unresolved_comments = self._select_unresolved_bot_comments(comments, agents_set)
            blocking_decision = decision_blocks and review_decision == "CHANGES_REQUESTED"
            if blocking_decision or unresolved_reviews or unresolved_comments:
                elapsed = max(0.0, time.monotonic() - (deadline - max(0, int(settle_seconds))))
                return ReviewResolution(
                    resolved=False,
                    review_decision=review_decision,
                    unresolved_reviews=unresolved_reviews,
                    unresolved_comments=unresolved_comments,
                    elapsed_seconds=elapsed,
                )
            now = time.monotonic()
            if now >= deadline:
                elapsed = max(0.0, now - (deadline - max(0, int(settle_seconds))))
                return ReviewResolution(
                    resolved=True,
                    review_decision=review_decision,
                    unresolved_reviews=[],
                    unresolved_comments=[],
                    elapsed_seconds=elapsed,
                )
            time.sleep(max(1, int(poll_interval)))

    def _fetch_pr_review_state(
        self,
        repo: str,
        pr_number: int,
    ) -> tuple[str, list[dict[str, object]], list[dict[str, object]]]:
        """Return ``(review_decision, reviews_list, comments_list)`` for a PR.

        Uses ``gh pr view --json reviewDecision,reviews`` for the decision +
        review list, then ``gh api repos/<repo>/pulls/<n>/comments`` for
        inline comments. Both calls degrade to empty results on subprocess
        failure so the caller can keep polling without raising.
        """
        import json as _json

        rc, stdout, _ = self._gh("pr_review_state", repo, pr=pr_number)
        review_decision = ""
        reviews: list[dict[str, object]] = []
        if rc == 0 and stdout.strip():
            try:
                payload = _json.loads(stdout)
                review_decision = str(payload.get("reviewDecision") or "")
                raw_reviews = payload.get("reviews") or []
                if isinstance(raw_reviews, list):
                    reviews = [r for r in raw_reviews if isinstance(r, dict)]
            except _json.JSONDecodeError:
                pass

        rc, stdout, _ = self._gh("pr_review_comments", repo, pr=pr_number)
        comments: list[dict[str, object]] = []
        if rc == 0 and stdout.strip():
            try:
                raw_comments = _json.loads(stdout)
                if isinstance(raw_comments, list):
                    comments = [c for c in raw_comments if isinstance(c, dict)]
            except _json.JSONDecodeError:
                pass

        return review_decision, reviews, comments

    @staticmethod
    def _select_unresolved_reviews(
        reviews: list[dict[str, object]],
        agents: set[str],
        decision_blocks: bool,
        review_decision: str,
    ) -> list[dict[str, str | int]]:
        """Select REQUEST_CHANGES reviews that should block merge.

        When *decision_blocks* is False, only reviews authored by an agent
        in *agents* are returned. When True, every REQUEST_CHANGES review
        is returned (since the decision itself blocks merge).
        """
        result: list[dict[str, str | int]] = []
        for review in reviews:
            state = str(review.get("state") or "")
            if state != "CHANGES_REQUESTED":
                continue
            author = ""
            author_field = review.get("author")
            if isinstance(author_field, dict):
                author = str(author_field.get("login") or "")
            if not decision_blocks and review_decision != "CHANGES_REQUESTED" and author not in agents:
                continue
            result.append(
                {
                    "reviewer": author,
                    "state": state,
                    "body": str(review.get("body") or ""),
                    "submitted_at": str(review.get("submittedAt") or ""),
                }
            )
        return result

    @staticmethod
    def _select_unresolved_bot_comments(
        comments: list[dict[str, object]],
        agents: set[str],
    ) -> list[dict[str, str | int]]:
        """Select inline comments authored by an agent in *agents*.

        Empty *agents* yields the empty list (phase no-op).
        """
        if not agents:
            return []
        result: list[dict[str, str | int]] = []
        for comment in comments:
            user = comment.get("user")
            login = ""
            if isinstance(user, dict):
                login = str(user.get("login") or "")
            if login not in agents:
                continue
            line_value = comment.get("line")
            line_int = int(line_value) if isinstance(line_value, int) else 0
            identifier = comment.get("id")
            result.append(
                {
                    "id": identifier if isinstance(identifier, int) and not isinstance(identifier, bool) else 0,
                    "author": login,
                    "path": str(comment.get("path") or ""),
                    "line": line_int,
                    "body": str(comment.get("body") or ""),
                    "created_at": str(comment.get("created_at") or ""),
                }
            )
        return result

    def checkout_default_branch(self, repo: str, repo_path: Path) -> None:
        """Check out the default branch and bring it up to date with the remote.

        Runs ``git checkout <default_branch>``, fetches the branch through the broker (:meth:`_fetch_origin`)
        and merges ``refs/remotes/origin/<default_branch>``, which is what ``git pull origin
        <default_branch>`` did, so the working tree is on a clean, up-to-date default branch after a merge.

        Args:
            repo: GitHub repository in ``owner/name`` format.
            repo_path: Local filesystem path to the repository.

        Raises:
            RuntimeError: If any git command fails, the default branch cannot
                be determined, or ``git_ops.local_only`` is true (no origin
                to pull from).
        """
        self._refuse_if_local_only("checkout_default_branch")
        default_branch = self._get_default_branch(repo_path, repo=repo)
        self._git(["checkout", default_branch], repo_path)
        self._fetch_origin(repo, repo_path, default_branch)
        self._git(["merge", f"refs/remotes/origin/{default_branch}"], repo_path)
        self.logger.info("Checked out default branch %s in %s", default_branch, repo_path)

    def rebase_and_force_push(self, repo: str, repo_path: Path, branch: str) -> None:
        """Rebase the current branch onto the remote default branch and force-push.

        Used as a one-time conflict recovery step when ``merge_pr`` raises
        :class:`ConflictingPRError`.  Runs:

        1. Fetch ``origin`` through the broker (:meth:`_fetch_origin`)
        2. ``git rebase origin/<default_branch>``
        3. :meth:`scan_before_push` on the rebased branch, then the ``lease`` push
           (``--force-with-lease``) through :meth:`_push`

        Args:
            repo: GitHub repository in ``owner/name`` format.
            repo_path: Local filesystem path to the repository.
            branch: Branch name to force-push after rebasing.

        Raises:
            RuntimeError: If any git command fails, or if ``git_ops.local_only``
                is true (no origin to fetch/push).
            SecretFindings: If the rebased commits hold a secret (nothing is pushed).
            SecretScanProblem: If the scanner is unavailable or its result cannot be trusted.
        """
        self._refuse_if_local_only("rebase_and_force_push")
        default_branch = self._get_default_branch(repo_path, repo=repo)
        self._fetch_origin(repo, repo_path)
        self._git(["rebase", f"origin/{default_branch}"], repo_path)
        receipt = self.scan_before_push(repo, repo_path, branch)
        self._push(repo, "lease", branch, receipt)
        self.logger.info("Rebased %s onto origin/%s and force-pushed", branch, default_branch)

    def update_parent_submodule_ref(self, repo: str, repo_path: Path, message: str) -> None:
        """Update the parent repo's submodule reference after a merge.

        All 4 target repos are git submodules of the workspace root.
        After committing and merging inside a submodule, the parent repo
        must stage the updated submodule pointer and commit it.

        Args:
            repo: GitHub repository in ``owner/name`` format.
            repo_path: Local filesystem path to the submodule.
            message: Commit message for the parent repo update.

        Raises:
            ValueError: If the repo is not in the allow-list.
            RuntimeError: If any git command fails.
        """
        validate_repo(repo)

        parent_path = WORKSPACE_ROOT
        submodule_name = repo_path.name

        # Pull latest default branch into the submodule so parent sees the merged commit
        self.checkout_default_branch(repo, repo_path)

        # Stage the submodule reference update in the parent
        self._git(["add", submodule_name], parent_path)
        self._git(["commit", "-m", message], parent_path)
        self.logger.info(
            "Updated parent submodule ref for %s in %s",
            submodule_name,
            parent_path,
        )

    # ------------------------------------------------------------------
    # Secret-scan push gate (spec 2 FR-9)
    # ------------------------------------------------------------------

    def scan_before_push(self, repo: str, repo_path: Path, src: str, *, timeout: int | None = None) -> ScanReceipt:
        """Scan exactly what a push of *src* (a branch, tag or commit id) would upload.

        Early feedback for the caller: the broker repeats this scan in its staging repository with its own
        verified gitleaks before anything leaves the machine (FR-15), because an agent controls this
        process's ``PATH``. The steps are :meth:`scan_against_listing`'s, with the server's live
        advertisement read through the broker (``ls-remote``).

        Args:
            repo: The canonical ``org/repo`` the push targets; the broker resolves its own checkout.
            repo_path: The repository to scan.
            src: The branch, tag or commit id about to be pushed.
            timeout: Overrides the default scan and git timeouts (a checkpoint deadline).

        Returns:
            A :class:`ScanReceipt` that :meth:`_push` checks before it asks the broker to upload anything.

        Raises:
            SecretFindings: A secret is in the content or a message of an unpushed commit.
            SecretScanUnavailable: The scanner or its rules cannot be used.
            SecretScanError: *src* does not resolve, the range holds a merge commit, or the scan
                result cannot be trusted.
            RuntimeError: A git command fails, or the broker cannot list the remote.
            BrokerUnavailable: Inside an agent session, no broker answers.
        """
        return self.scan_against_listing(
            repo_path, src, lambda: push_broker.client().ls_remote(repo, []), timeout=timeout
        )

    def scan_against_listing(
        self,
        repo_path: Path,
        src: str,
        advertised: Callable[[], str],
        *,
        timeout: int | None = None,
    ) -> ScanReceipt:
        """Scan exactly what a push of *src* would upload, given the remote's advertisement (FR-9).

        1. Verify the scanner (:func:`secret_scan.verify_scanner`).
        2. Read the server's advertisement with *advertised* (``git ls-remote`` output: every object id the
           server holds under any ref). Push negotiation uploads only objects those refs do not reach, so
           this is the exact exclusion set. Local remote-tracking refs are never trusted: they go stale
           after a remote deletion.
        3. Keep the advertised ids that exist in *repo_path*; the rest cannot be negotiated and are dropped.
        4. Walk ``<src> --not <kept ids>`` to find the new commits and the boundary below them.
        5. No new commit means nothing is uploaded: return a zero-commit receipt without scanning.
           A merge commit in the range is refused, because gitleaks scans patches and a merge's
           resolution has none.
        6. Scan the range with gitleaks and require its commit count to equal the number of new
           commits (gitleaks exits 0 on a revision it cannot resolve), then scan every commit
           message.

        Both the CLI (:meth:`scan_before_push`) and the broker's staging scan call this, so the two scans
        compute the same range.

        Raises:
            SecretFindings: A secret is in the content or a message of an unpushed commit.
            SecretScanUnavailable: The scanner or its rules cannot be used.
            SecretScanError: *src* does not resolve, the range holds a merge commit, or the scan
                result cannot be trusted.
            RuntimeError: A git command fails.
        """
        secret_scan.verify_scanner()
        src_sha = self._resolve_object(repo_path, src, timeout=timeout)
        src_commit = self._resolve_object(repo_path, src, peel_to_commit=True, timeout=timeout)
        excluded = self._advertised_objects_known_locally(repo_path, advertised(), timeout=timeout)
        new_commits, boundary = self._unpushed_commits(repo_path, src_commit, excluded, timeout=timeout)
        if not new_commits:
            return self._passed(repo_path, src_sha, 0)

        findings = list(
            secret_scan.scan_range(repo_path, src_commit, boundary, expected_commits=len(new_commits), timeout=timeout)
        )
        messages = self._commit_messages(repo_path, src_commit, boundary, new_commits, timeout=timeout)
        findings.extend(secret_scan.scan_commit_messages(messages, timeout=timeout))
        if findings:
            sources = {finding.source for finding in findings}
            source = sources.pop() if len(sources) == 1 else secret_scan.SOURCE_PUSH_RANGE
            raise secret_scan.SecretFindings(findings, source)
        return self._passed(repo_path, src_sha, len(new_commits))

    @staticmethod
    def _passed(repo_path: Path, src_sha: str, commits: int) -> ScanReceipt:
        """Log a passing scan and return its receipt."""
        _gate_logger.info("[SECRET_SCAN_PASSED] %s commits=%d", src_sha[:7], commits)
        return ScanReceipt(repo_path=repo_path, src_sha=src_sha, commits=commits)

    def _resolve_object(
        self, repo_path: Path, name: str, *, peel_to_commit: bool = False, timeout: int | None = None
    ) -> str:
        """Return the object id *name* names, or the commit it peels to when *peel_to_commit*.

        Raises:
            SecretScanError: *name* is not a revision name or does not resolve.
        """
        if not name or name.startswith("-"):
            raise secret_scan.SecretScanError("the push source is not a revision name")
        revision = f"{name}^{{commit}}" if peel_to_commit else name
        try:
            _, resolved, _ = self._git(["rev-parse", "--verify", revision], repo_path, timeout=timeout)
        except RuntimeError as exc:
            raise secret_scan.SecretScanError("the push source cannot be resolved") from exc
        object_id = resolved.strip()
        if not secret_scan.OBJECT_ID_RE.match(object_id):
            raise secret_scan.SecretScanError("the push source did not resolve to an object id")
        return object_id

    def _advertised_objects_known_locally(self, repo_path: Path, listing: str, *, timeout: int | None) -> list[str]:
        """Return the commit and tag ids in the ``git ls-remote`` *listing* that also exist in this repository."""
        advertised: list[str] = []
        for line in listing.splitlines():
            object_id = line.split("\t", 1)[0].strip()
            if not secret_scan.OBJECT_ID_RE.match(object_id):
                raise secret_scan.SecretScanError("git ls-remote printed an unexpected line")
            advertised.append(object_id)
        unique = list(dict.fromkeys(advertised))
        if not unique:
            return []
        _, checked, _ = self._git(
            ["cat-file", "--batch-check=%(objectname) %(objecttype)"],
            repo_path,
            timeout=timeout,
            input_text="\n".join(unique) + "\n",
        )
        known: list[str] = []
        for line in checked.splitlines():
            fields = line.split()
            if len(fields) == 2 and fields[1] in _EXCLUDABLE_OBJECT_TYPES:
                known.append(fields[0])
        return known

    def _unpushed_commits(
        self, repo_path: Path, src_commit: str, excluded: Sequence[str], *, timeout: int | None
    ) -> tuple[list[str], list[str]]:
        """Return ``(new commits, boundary commits)`` of *src_commit* above the *excluded* ids.

        Raises:
            SecretScanError: A new commit is a merge, or git printed an unexpected line.
        """
        _, listing, _ = self._git(
            ["rev-list", "--boundary", "--parents", src_commit, "--stdin"],
            repo_path,
            timeout=timeout,
            input_text="".join(f"^{object_id}\n" for object_id in excluded),
        )
        new_commits: list[str] = []
        boundary: list[str] = []
        for line in listing.splitlines():
            fields = line.split()
            commit = fields[0].removeprefix("-") if fields else ""
            if not secret_scan.OBJECT_ID_RE.match(commit):
                raise secret_scan.SecretScanError("git rev-list printed an unexpected line")
            if fields[0].startswith("-"):
                boundary.append(commit)
                continue
            if len(fields) > 2:
                raise secret_scan.SecretScanError("merge commit in push range")
            new_commits.append(commit)
        return new_commits, boundary

    def _commit_messages(
        self,
        repo_path: Path,
        src_commit: str,
        boundary: Sequence[str],
        new_commits: Sequence[str],
        *,
        timeout: int | None,
    ) -> list[tuple[str, str]]:
        """Return ``(commit id, message)`` for exactly the *new_commits* of the range.

        Raises:
            SecretScanError: ``git log`` does not list the same commits ``git rev-list`` found.
        """
        _, log, _ = self._git(
            ["log", f"--format=%H{_LOG_FIELD_SEPARATOR}%B{_LOG_RECORD_SEPARATOR}", "--stdin"],
            repo_path,
            timeout=timeout,
            input_text=f"{src_commit}\n" + "".join(f"^{object_id}\n" for object_id in boundary),
        )
        messages: list[tuple[str, str]] = []
        for record in log.split(_LOG_RECORD_SEPARATOR):
            entry = record.lstrip("\n")
            if not entry:
                continue
            commit, separator, message = entry.partition(_LOG_FIELD_SEPARATOR)
            if not separator or not secret_scan.OBJECT_ID_RE.match(commit):
                raise secret_scan.SecretScanError("git log printed an unexpected line")
            messages.append((commit, message))
        if sorted(commit for commit, _ in messages) != sorted(new_commits):
            raise secret_scan.SecretScanError("git log and git rev-list disagree about the commits in the push range")
        return messages

    def _refuse_staged_secrets(self, repo_path: Path) -> None:
        """Raise :class:`SecretFindings` when the staged changes hold a secret; run before ``git commit``.

        Under ``git_ops.local_only`` nothing is ever pushed, so there is nothing to scan and the
        scanner is not required (spec 4.8): the method returns without running it.
        """
        if RUNTIME_CONFIG.git_ops.local_only:
            self.logger.info("Staged secret scan skipped in %s: git_ops.local_only pushes nothing", repo_path)
            return
        findings = secret_scan.scan_staged(repo_path)
        if findings:
            raise secret_scan.SecretFindings(findings, secret_scan.SOURCE_STAGED)

    def _push(self, repo: str, kind: str, ref: str, receipt: ScanReceipt) -> None:
        """Ask the broker to push *ref*: one of two methods that request an upload (see :meth:`mirror_checkpoints`).

        The broker fetches *ref* from the checkout into its staging repository, requires it to equal the
        object *receipt* scanned (so nothing changes between the scan and the push), repeats the scan there
        and pushes from staging. The three kinds are the only shapes it accepts: ``branch`` and ``tag`` are
        plain pushes and ``lease`` is ``--force-with-lease``; a delete, ``--all``, ``--mirror`` and ``+``
        refspecs are not expressible.

        Args:
            repo: The canonical ``org/repo`` to push to.
            kind: ``branch``, ``tag`` or ``lease``.
            ref: The branch or tag name.
            receipt: The receipt of :meth:`scan_before_push` for *ref*.

        Raises:
            RuntimeError: Git fails, in the broker or here.
            SecretScanError: *ref* does not resolve, or moved after the scan.
            SecretFindings: The broker's own scan found a secret.
            BrokerRefused: The broker refused the request.
        """
        namespace = "tags" if kind == "tag" else "heads"
        resolved = self._resolve_object(receipt.repo_path, f"refs/{namespace}/{ref}")
        if resolved != receipt.src_sha:
            raise secret_scan.SecretScanError("push source changed after scan")
        push_broker.client().push(repo, kind, ref, receipt.src_sha)

    # ------------------------------------------------------------------
    # Secret-fix loop primitives (spec 2 FR-10, FR-11)
    # ------------------------------------------------------------------

    def unpushed_range(
        self, repo: str, repo_path: Path, src: str, *, timeout: int | None = None
    ) -> tuple[list[str], list[str]]:
        """Return ``(new commits, boundary commits)`` of a push of *src*; the new commits come newest first.

        The range :meth:`scan_before_push` scans, read from the server's live advertisement. The history fold
        needs it to name the flagged commit's place in the range and the commit directly below the range.

        Raises:
            SecretScanError: *src* does not resolve, the range holds a merge commit, or git printed an
                unexpected line.
            RuntimeError: A git command fails or the broker cannot list the remote.
        """
        src_commit = self._resolve_object(repo_path, src, peel_to_commit=True, timeout=timeout)
        excluded = self._advertised_objects_known_locally(
            repo_path, push_broker.client().ls_remote(repo, []), timeout=timeout
        )
        return self._unpushed_commits(repo_path, src_commit, excluded, timeout=timeout)

    def staged_secret_suppressions(self, repo_path: Path) -> list[str]:
        """Return the staged paths that would silence a secret finding instead of removing the secret.

        A path qualifies when it is a gitleaks rules or ignore file or sits under the operator-owned config
        directory (:func:`_is_secret_fix_forbidden_path`), or when its staged diff *adds* a line holding the
        inline allow marker. Removing the marker is the fix, so a removed or unchanged line never counts.
        The paths are unique and sorted.
        """
        _, listing, _ = self._git(["diff", "--cached", "--name-only", "--no-renames", "-z"], repo_path)
        offending = {
            path
            for path in listing.split("\0")
            if path and (_is_secret_fix_forbidden_path(path) or self._staged_diff_adds_marker(repo_path, path))
        }
        return sorted(offending)

    def _staged_diff_adds_marker(self, repo_path: Path, path: str) -> bool:
        """Whether the staged diff of *path* adds a line containing the inline allow marker."""
        _, diff, _ = self._git(
            ["diff", "--cached", "--no-renames", "--no-ext-diff", "--no-textconv", "-U0", "--", f":(literal){path}"],
            repo_path,
        )
        in_hunk = False
        for line in diff.splitlines():
            if line.startswith("@@"):
                in_hunk = True
            elif in_hunk and line.startswith("+") and SECRET_SUPPRESSION_MARKER in line:
                return True
        return False

    def fold_fix_into_unpushed(self, repo_path: Path, branch: str, target_commit: str, boundary: str) -> int:
        """Fold the staged fix into *target_commit*, an unpushed commit, and return how many commits were rewritten.

        Spec 4.11 steps 1 to 4: every precondition is checked first, then ``git commit --fixup=<target>`` records
        the staged fix as a new commit (never ``--amend``) and ``git rebase --autosquash <boundary>`` folds it into
        the target without an editor (git 2.44 or later). Only commits that were never on the remote are rewritten,
        so the next push is a plain fast-forward. No force option, ``reset --hard``, ``filter-branch`` or
        ``--no-verify`` is ever used.

        If the rebase does not complete (a later commit conflicts with the fix is the usual cause) the rebase is
        aborted and the branch is moved back to its original commit with ``reset --soft``, which keeps the fix
        staged: HEAD and the index are as they were before the attempt.

        Args:
            repo_path: The repository.
            branch: The branch HEAD must be on.
            target_commit: Full id of the oldest flagged commit; it must be unpushed.
            boundary: Full id of the commit directly below the unpushed commits (the rebase base).

        Returns:
            The number of commits whose ids changed: the target and every unpushed commit above it.

        Raises:
            ValueError: *branch* is not a valid branch name.
            SecretHistoryRewriteError: A precondition fails, git refuses the fixup commit, or the rebase does not
                complete. HEAD is unchanged in every case.
        """
        _require_valid_branch_name(branch)
        for role, value in (("target commit", target_commit), ("boundary", boundary)):
            if not secret_scan.OBJECT_ID_RE.match(value):
                raise SecretHistoryRewriteError(f"the {role} is not a full commit id")
        original_head, unpushed = self._check_fold_preconditions(repo_path, branch, target_commit, boundary)
        try:
            self._git(["commit", f"--fixup={target_commit}"], repo_path)
        except RuntimeError:
            raise SecretHistoryRewriteError(
                "git refused the fixup commit (a commit hook rejected it or the index is empty)"
            ) from None
        try:
            self._git(["rebase", "--autosquash", boundary], repo_path)
        except RuntimeError:
            self._restore_head_after_failed_fold(repo_path, original_head)
            raise SecretHistoryRewriteError(
                "the autosquash rebase did not complete (a later commit conflicts with the fix); "
                "the rebase was aborted and HEAD restored"
            ) from None
        return unpushed.index(target_commit) + 1

    def _check_fold_preconditions(
        self, repo_path: Path, branch: str, target_commit: str, boundary: str
    ) -> tuple[str, list[str]]:
        """Check every FR-11 precondition and return ``(HEAD, unpushed commits newest first)``.

        Raises:
            SecretHistoryRewriteError: HEAD is off *branch*, the range above *boundary* is empty, not based on
                *boundary*, or holds a merge commit, *target_commit* is not in it, tracked files have unstaged
                changes, or nothing is staged.
        """
        _, current, _ = self._git(["rev-parse", "--abbrev-ref", "HEAD"], repo_path)
        if current.strip() != branch:
            raise SecretHistoryRewriteError(f"HEAD is on '{current.strip()}', not on branch '{branch}'")
        unpushed = self._unpushed_chain(repo_path, boundary)
        if target_commit not in unpushed:
            raise SecretHistoryRewriteError(
                f"the flagged commit {target_commit[:7]} is not an unpushed commit (the remote already has it)"
            )
        _, unstaged, _ = self._git(["diff", "--name-only"], repo_path)
        if unstaged.strip():
            names = ", ".join(unstaged.split())
            raise SecretHistoryRewriteError(f"tracked files have unstaged changes: {names}")
        _, staged, _ = self._git(["diff", "--cached", "--name-only"], repo_path)
        if not staged.strip():
            raise SecretHistoryRewriteError("no fix is staged")
        _, head, _ = self._git(["rev-parse", "HEAD"], repo_path)
        return head.strip(), unpushed

    def _unpushed_chain(self, repo_path: Path, boundary: str) -> list[str]:
        """Return the commits in ``<boundary>..HEAD`` newest first, requiring a straight line down to *boundary*.

        Raises:
            SecretHistoryRewriteError: *boundary* cannot be listed, the range is empty or holds a merge commit,
                or the oldest commit in it does not sit directly on *boundary*.
        """
        try:
            _, listing, _ = self._git(["rev-list", "--parents", f"{boundary}..HEAD"], repo_path)
        except RuntimeError:
            raise SecretHistoryRewriteError("cannot list the unpushed commits above the boundary") from None
        entries = [line.split() for line in listing.splitlines() if line.strip()]
        if not entries:
            raise SecretHistoryRewriteError("there are no unpushed commits above the boundary")
        if any(len(fields) > 2 for fields in entries):
            raise SecretHistoryRewriteError("the unpushed commits include a merge commit")
        if entries[-1][1:] != [boundary]:
            raise SecretHistoryRewriteError("the boundary is not the commit directly below the unpushed commits")
        return [fields[0] for fields in entries]

    def _restore_head_after_failed_fold(self, repo_path: Path, original_head: str) -> None:
        """Abort a rebase that is in progress and move the branch back to *original_head*, keeping the fix staged.

        The fixup commit is the only commit the fold added, and ``rebase --abort`` returns to it. ``reset --soft``
        moves the branch back below it without touching the index or the working tree, so the executor's fix
        stays staged. ``reset --hard`` would discard it and is never used.
        """
        if self._rebase_in_progress(repo_path):
            self._git(["rebase", "--abort"], repo_path)
        self._git(["reset", "--soft", original_head], repo_path)

    def _rebase_in_progress(self, repo_path: Path) -> bool:
        """Whether a rebase has started and not finished (a pre-rebase hook can stop one before it starts)."""
        for name in ("rebase-merge", "rebase-apply"):
            _, resolved, _ = self._git(["rev-parse", "--git-path", name], repo_path)
            location = Path(resolved.strip())
            if (location if location.is_absolute() else repo_path / location).exists():
                return True
        return False

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get_default_branch(self, repo_path: Path, repo: str = "") -> str:
        """Return the default branch name for the repo (e.g. ``main``, ``main3``).

        Resolution order:
        1. YAML ``repos.<repo>.default_branch`` when *repo* is provided and configured.
        2. ``git rev-parse --abbrev-ref origin/HEAD`` fallback.

        When ``git_ops.local_only`` is true, only step 1 is honored. The
        ``origin/HEAD`` fallback is unavailable (no remote) and raises with
        a clear "default_branch is required for local-only repos" message.

        Raises:
            RuntimeError: If no YAML branch is configured and the git fallback
                cannot determine the default branch (or the fallback is
                disabled in local-only mode).
        """
        if repo:
            configured = get_configured_default_branch(repo, RUNTIME_CONFIG)
            if configured:
                return configured

        if RUNTIME_CONFIG.git_ops.local_only:
            raise RuntimeError(
                f"Cannot determine default branch in {repo_path}: git_ops.local_only "
                f"is true but repo {repo!r} has no default_branch configured in "
                "devbench.yaml. Set repos.<repo>.default_branch explicitly; the "
                "origin/HEAD fallback is unavailable in local-only mode."
            )

        rc, stdout, _ = run_command(
            ["git", "rev-parse", "--abbrev-ref", "origin/HEAD"],
            cwd=repo_path,
        )
        if rc != 0 or not stdout.strip():
            raise RuntimeError(
                f"Cannot determine default branch in {repo_path}. "
                "Run 'git remote set-head origin --auto' to configure it."
            )
        return stdout.strip().removeprefix("origin/")

    # ------------------------------------------------------------------
    # Remote work: every operation goes through the push broker (spec 2 FR-15)
    # ------------------------------------------------------------------

    def _fetch_origin(self, repo: str, repo_path: Path, branch: str | None = None) -> None:
        """Fetch the remote's branches (or just *branch*) into ``refs/remotes/origin/*`` of *repo_path*.

        The broker fetches from the remote into its staging repository and names it; this process then
        fetches from staging over the file protocol, which needs no credential. What ``git fetch origin``
        did in one step is two steps, and the checkout's own ``origin`` configuration plays no part.

        Raises:
            RuntimeError: The broker's fetch or the local fetch from staging fails.
        """
        staging = push_broker.client().fetch(repo, branch or "*")
        self._fetch_from_staging(staging, repo_path)

    def _fetch_from_staging(self, staging: str, repo_path: Path) -> None:
        """Fetch the broker's staged copy of the remote branches into ``refs/remotes/origin/*``.

        The one ``git fetch`` that runs in this process: its source is a local staging path the broker
        returned, so it touches no network and no credential.
        """
        refspec = f"+{BROKER_REMOTE_REFS_NAMESPACE}/heads/*:refs/remotes/origin/*"
        rc, _, stderr = run_command(["git", "fetch", "--no-tags", "--quiet", staging, refspec], cwd=repo_path)
        if rc != 0:
            raise RuntimeError(f"git fetch from the broker's staging repository failed (exit {rc}): {stderr.strip()}")

    @staticmethod
    def _canonical_repo_for(repo_path: Path) -> str:
        """Return the configured ``org/repo`` whose checkout is *repo_path*.

        Raises:
            RuntimeError: *repo_path* is not a configured checkout.
        """
        resolved = repo_path.resolve()
        for repo, path in REPO_LOCAL_PATHS.items():
            if path.resolve() == resolved:
                return repo
        raise RuntimeError(f"{repo_path} is not a configured checkout; the broker names repositories, never paths")

    def _delete_remote_checkpoint(self, repo_path: Path, ref: str, *, timeout: int | None = None) -> None:
        """Ask the broker to delete the checkpoint *ref* of the repository checked out at *repo_path*.

        The client is created here, in the caller's thread, so that a failure to create it surfaces to the caller.
        With a *timeout* only the one broker call is bounded (``0`` is a deadline, not the absence of one); the
        broker's own work is not, and may still finish after the call was abandoned. Without one the client's own
        limit applies.
        """
        repo = self._canonical_repo_for(repo_path)
        unit_id = ref.removeprefix(f"{CHECKPOINT_REF_PREFIX}/")
        client = push_broker.client()
        if timeout is None:
            client.delete_checkpoint(repo, unit_id)
            return
        self._call_within(timeout, lambda: client.delete_checkpoint(repo, unit_id), operation="delete")

    def reply_review_thread(self, repo: str, pr_number: int, thread_id: str, body: str) -> None:
        """Post *body* as a reply on a pull-request review thread, through the broker.

        The text is scanned here first (early feedback); the broker scans it again before anything is posted.

        Args:
            repo: The canonical ``org/repo`` the pull request belongs to.
            pr_number: The pull-request number.
            thread_id: The numeric id of a review comment in the thread.
            body: The reply text.

        Raises:
            ValueError: The repo is not in the allow-list.
            SecretFindings: The reply holds a secret (``source="pr-text"``); nothing is posted.
            SecretScanProblem: The scanner is unavailable or its result cannot be trusted.
            RuntimeError: GitHub refuses the reply.
        """
        validate_repo(repo)
        findings = secret_scan.scan_text(body, source=secret_scan.SOURCE_PR_TEXT)
        if findings:
            raise secret_scan.SecretFindings(findings, secret_scan.SOURCE_PR_TEXT)
        push_broker.client().reply_review_thread(repo, pr_number, thread_id, body)

    def _git(
        self,
        args: list[str],
        cwd: Path,
        *,
        timeout: int | None = None,
        input_text: str | None = None,
    ) -> tuple[int, str, str]:
        """Run a local ``git`` command, raising ``RuntimeError`` on failure.

        Remote subcommands (:data:`_REMOTE_GIT_SUBCOMMANDS`) are refused: they run in the push broker, which
        holds the GitHub token and pushes only from its own staging repository (spec 2 FR-15). The one form
        accepted is the exact checkpoint-ref delete ``["push", "origin", "--delete",
        "refs/devbench/checkpoint/<id>"]``, which uploads no objects and goes to the broker's
        ``delete_checkpoint`` operation. An upload is :meth:`_push`, which requires a secret-scan receipt,
        so a caller that reaches for ``_git`` cannot push anything (spec 2 FR-9).

        *timeout* overrides the default command timeout and *input_text* is written to the child's
        standard input; both are forwarded to :func:`run_command` only when given. The delete form honours
        *timeout* too: the broker call is abandoned after that many seconds, and omitted, the client's own limit
        applies. Every command here is local, so none needs a token and each runs with the process environment
        unchanged.

        Each command that runs writes two DEBUG records. ``git cmd=`` shows the argument list with the value of ``-m``,
        ``--message``, ``--author`` and ``--trailer``, in the separate and the attached form, replaced by its length.
        ``git exit=`` shows the exit code and, for the subcommands of :data:`_GIT_SUBCOMMANDS_WITH_LOGGED_OUTPUT`, the
        first ``RAW_RESPONSE_PREVIEW_CHARS`` characters of each stream; for every other subcommand it shows only the
        length of each stream, because what they print can be a commit message, a diff or the text of a hook. The
        ``RuntimeError`` of a failed command names the argument list the same way and keeps git's standard error,
        which callers show as git's reason.

        Raises:
            RuntimeError: For a remote subcommand, or a non-zero git exit.
        """
        subcommand = args[0] if args else ""
        if subcommand in _REMOTE_GIT_SUBCOMMANDS:
            # The only remote delete allowed is a checkpoint ref, whose id the broker validates with the same
            # pattern. A delete uploads no objects, so it needs no scan.
            checkpoint_prefix = f"{CHECKPOINT_REF_PREFIX}/"
            is_checkpoint_delete = (
                len(args) == 4
                and args[1:3] == ["origin", "--delete"]
                and args[3].startswith(checkpoint_prefix)
                and push_broker.CHECKPOINT_UNIT_ID_RE.match(args[3].removeprefix(checkpoint_prefix)) is not None
            )
            if not is_checkpoint_delete:
                raise RuntimeError(f"git {subcommand} must go through push_broker.client()")
            self._delete_remote_checkpoint(cwd, args[3], timeout=timeout)
            return 0, "", ""
        cmd = ["git"] + args
        cmd_for_log = _git_argv_for_log(cmd)
        self.logger.debug("git cmd=%r cwd=%s", cmd_for_log, cwd)
        extra: dict[str, Any] = {}
        if timeout is not None:
            extra["timeout"] = timeout
        if input_text is not None:
            extra["input_text"] = input_text
        rc, stdout, stderr = run_command(cmd, cwd=cwd, **extra)
        logs_text = subcommand in _GIT_SUBCOMMANDS_WITH_LOGGED_OUTPUT
        self.logger.debug(
            "git exit=%d stdout=%s stderr=%s",
            rc,
            _git_stream_for_log(stdout, shown=logs_text),
            _git_stream_for_log(stderr, shown=logs_text),
        )
        if rc != 0:
            # run_command repeats the whole command line in the text of a command that ran out of time
            reason = stderr.strip().replace(" ".join(cmd), " ".join(cmd_for_log))
            raise RuntimeError(f"{' '.join(cmd_for_log)} failed (exit {rc}): {reason}")
        return rc, stdout, stderr

    def _gh(
        self,
        op: str,
        repo: str,
        *,
        timeout: int | None = None,
        **params: str | int,
    ) -> tuple[int, str, str]:
        """Run one operation of the broker's ``gh`` table for *repo*; return ``(returncode, stdout, stderr)``.

        Args:
            op: The table operation (``find_open_pr``, ``create_pr``, ``merge_pr``, ...). The broker builds
                the exact ``gh`` argv from *op* and *params*; nothing else can be asked of it.
            repo: GitHub repository in ``owner/name`` format; the broker targets it with ``--repo`` or in
                the API path.
            timeout: Maximum seconds the broker lets ``gh`` run. Omitted, the configured API timeout applies.
            **params: The operation's parameters (branch, PR number, run id, ...).

        Raises:
            subprocess.TimeoutExpired: ``gh`` ran past *timeout*.
            BrokerRefused: The broker refused the request (an unknown operation or an invalid parameter).
            RuntimeError: ``gh`` cannot run.
        """
        request: dict[str, object] = {"repo": repo, **params}
        if timeout is not None:
            request["timeout"] = timeout
        return push_broker.client().gh(op, request)
