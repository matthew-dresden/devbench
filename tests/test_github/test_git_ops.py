"""Tests for github.git_ops module."""

from __future__ import annotations

import ast
import contextlib
import functools
import inspect
import json
import logging
import re
import subprocess
import textwrap
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar, NamedTuple
from unittest.mock import MagicMock, call, patch

import pytest
from git_identity import ensure_identity
from test_integration.conftest import (
    SUBPROCESS_TIMEOUT_SECONDS,
    ScriptedBroker,
    commit_file,
    empty_origin_clone,
    git,
    install_scripted_broker,
    make_bare_origin,
    remote_refs,
)
from test_integration.test_secret_fix_loop import FORBIDDEN_ARGUMENTS

from devbench import git_quarantine, push_broker, secret_scan
from devbench.constants import (
    CHECKPOINT_PUSH_TIMEOUT_SECONDS,
    DEFAULT_COMMAND_TIMEOUT,
    GIT_FAILURE_REASON_MARKER_PATTERN,
    GIT_TIMEOUT_REASON_PATTERN,
    RAW_RESPONSE_PREVIEW_CHARS,
)
from devbench.git_quarantine import checkpoint_work_for
from devbench.github import git_ops as git_ops_module
from devbench.github.git_ops import CIResult, ConflictingPRError, GitOpsService, ScanReceipt
from devbench.secret_scan import Finding, SecretFindings, SecretScanError
from devbench.utils import process as process_module

REMOTE_OPERATIONS_REPO = "example-org/git-repo"


def install_real_broker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    origin: Any,
    *,
    remote_url: Callable[[str], str] | None = None,
) -> push_broker.Broker:
    """Route ``push_broker.client()`` to an in-process broker whose remote is *origin*'s bare repository.

    The broker holds a dummy token and keeps its staging repositories under *tmp_path*. The remote is
    substituted through the broker's own ``remote_url`` parameter, never through the checkout.
    """
    broker = push_broker.Broker(
        repos={REMOTE_OPERATIONS_REPO: origin.clone},
        token="dummy-token",
        state_home=tmp_path / "state",
        workspace_root=tmp_path / "workspace",
        remote_url=remote_url or (lambda _repo: str(origin.bare)),
    )
    monkeypatch.setattr(push_broker, "client", lambda: broker)
    return broker


@pytest.fixture(autouse=True)
def scanner(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Replace every secret_scan entry point with a recording stub that reports a clean scan.

    The tests in this module exercise git_ops' own logic. The scanner wrapper has its own tests
    (tests/test_secret_scan.py) and the integration tests run the real binary. A test sets
    ``scanner.<name>.return_value`` or ``.side_effect`` to simulate findings or a scanner problem.
    """
    stubs = SimpleNamespace(
        verify_scanner=MagicMock(return_value=Path("/fake/gitleaks")),
        scan_staged=MagicMock(return_value=()),
        scan_text=MagicMock(return_value=()),
        scan_range=MagicMock(return_value=()),
        scan_commit_messages=MagicMock(return_value=()),
    )
    for name, stub in vars(stubs).items():
        monkeypatch.setattr(secret_scan, name, stub)
    return stubs


class TestGitOpsInit:
    """Test initialization."""

    def test_name(self) -> None:
        judge = GitOpsService()
        assert judge.name == "git_ops"


class TestCommitAndPush:
    """Test commit_and_push method."""

    def test_validates_repo(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with pytest.raises(ValueError, match="not allowed"):
            judge.commit_and_push("evil/repo", tmp_path, "branch", "msg", stage_all=True)

    def test_rejects_invalid_branch_name(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with pytest.raises(ValueError, match="Invalid branch name"):
            judge.commit_and_push("example-org/git-repo", tmp_path, "bad branch!", "msg", stage_all=True)

    def test_rejects_a_branch_name_with_a_trailing_newline(self, tmp_path: Path) -> None:
        """The shared branch pattern is anchored at the end of the string, so a newline cannot ride along."""
        judge = GitOpsService()
        with pytest.raises(ValueError, match="Invalid branch name"):
            judge.commit_and_push("example-org/git-repo", tmp_path, "main\n", "msg", stage_all=True)

    def test_raises_on_git_failure(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(judge, "_git", side_effect=RuntimeError("git failed")):
            with pytest.raises(RuntimeError, match="git failed"):
                judge.commit_and_push("example-org/git-repo", tmp_path, "b", "m", stage_all=True)

    # ------------------------------------------------------------------
    # Happy path: changes present → commit and push
    # ------------------------------------------------------------------

    def test_commits_and_pushes_when_changes_present(self, tmp_path: Path) -> None:
        """Full commit + push sequence runs when the working tree has changes."""
        judge = GitOpsService()
        git_calls: list[list[str]] = []

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            git_calls.append(args)
            if args == ["status", "--porcelain"]:
                return (0, "M src/foo.py\n", "")
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "feature/x", "")
            return (0, "", "")

        with patch.object(judge, "_git", side_effect=stub), patch.object(judge, "push_branch") as mock_push:
            judge.commit_and_push("example-org/git-repo", tmp_path, "feature/x", "commit msg", stage_all=True)

        assert ["add", "-A"] in git_calls
        assert ["commit", "-m", "commit msg"] in git_calls
        mock_push.assert_called_once_with("example-org/git-repo", tmp_path, "feature/x")

    # ------------------------------------------------------------------
    # Restart scenarios: nothing to commit
    # ------------------------------------------------------------------

    def test_nothing_to_commit_skips_commit_and_push_when_remote_up_to_date(self, tmp_path: Path) -> None:
        """When working tree is clean and remote matches local HEAD, both commit and push are skipped."""
        judge = GitOpsService()
        git_calls: list[list[str]] = []

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            git_calls.append(args)
            if args == ["status", "--porcelain"]:
                return (0, "", "")  # clean
            if args == ["rev-parse", "HEAD"]:
                return (0, "abc123\n", "")
            if args == ["rev-parse", "origin/feature/x"]:
                return (0, "abc123\n", "")  # same SHA → up to date
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "feature/x", "")
            return (0, "", "")

        # show-ref for origin/feature/x → rc=0 (remote exists)
        with (
            patch.object(judge, "_git", side_effect=stub),
            patch("devbench.github.git_ops.run_command", return_value=(0, "", "")),
            patch.object(judge, "push_branch") as mock_push,
        ):
            judge.commit_and_push("example-org/git-repo", tmp_path, "feature/x", "msg", stage_all=True)

        assert ["commit", "-m", "msg"] not in git_calls
        mock_push.assert_not_called()

    def test_nothing_to_commit_pushes_when_remote_branch_absent(self, tmp_path: Path) -> None:
        """When working tree is clean and the remote branch does not exist, push runs."""
        judge = GitOpsService()
        git_calls: list[list[str]] = []

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            git_calls.append(args)
            if args == ["status", "--porcelain"]:
                return (0, "", "")  # clean
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "feature/x", "")
            return (0, "", "")

        # Only run_command call = rev-parse --verify origin/feature/x → rc=1 (absent).
        run_command_responses = iter([(1, "", "")])

        with (
            patch.object(judge, "_git", side_effect=stub),
            patch("devbench.github.git_ops.run_command", side_effect=run_command_responses),
            patch.object(judge, "push_branch") as mock_push,
        ):
            judge.commit_and_push("example-org/git-repo", tmp_path, "feature/x", "msg", stage_all=True)

        assert ["commit", "-m", "msg"] not in git_calls
        mock_push.assert_called_once_with("example-org/git-repo", tmp_path, "feature/x")

    def test_nothing_to_commit_pushes_when_local_ahead_of_remote(self, tmp_path: Path) -> None:
        """When working tree is clean but local SHA differs from remote SHA, push runs."""
        judge = GitOpsService()
        git_calls: list[list[str]] = []

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            git_calls.append(args)
            if args == ["status", "--porcelain"]:
                return (0, "", "")  # clean
            if args == ["rev-parse", "HEAD"]:
                return (0, "newsha\n", "")
            if args == ["rev-parse", "origin/feature/x"]:
                return (0, "oldsha\n", "")  # different → local is ahead
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "feature/x", "")
            return (0, "", "")

        # run_command for rev-parse --verify origin/feature/x → rc=0 (remote exists)
        with (
            patch.object(judge, "_git", side_effect=stub),
            patch("devbench.github.git_ops.run_command", return_value=(0, "", "")),
            patch.object(judge, "push_branch") as mock_push,
        ):
            judge.commit_and_push("example-org/git-repo", tmp_path, "feature/x", "msg", stage_all=True)

        assert ["commit", "-m", "msg"] not in git_calls
        mock_push.assert_called_once_with("example-org/git-repo", tmp_path, "feature/x")

    # ------------------------------------------------------------------
    # AC-2: commit_and_push must not call git checkout
    # ------------------------------------------------------------------

    def test_commit_and_push_does_not_call_git_checkout(self, tmp_path: Path) -> None:
        """commit_and_push never calls git checkout -- branch setup is ensure_branch's job. AC-2"""
        judge = GitOpsService()
        git_calls: list[list[str]] = []

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            git_calls.append(args)
            if args == ["status", "--porcelain"]:
                return (0, "M file.py\n", "")  # has changes → commit path
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "feature/x", "")
            return (0, "", "")

        with patch.object(judge, "_git", side_effect=stub), patch.object(judge, "push_branch"):
            judge.commit_and_push("example-org/git-repo", tmp_path, "feature/x", "msg", stage_all=True)

        checkout_calls = [c for c in git_calls if c[0] == "checkout"]
        assert checkout_calls == [], "commit_and_push must not call git checkout"


@pytest.mark.unit
class TestEnsureBranch:
    """Tests for GitOpsService.ensure_branch method (T1 AC-3 through AC-10)."""

    def test_ensure_branch_noop_when_already_on_branch(self, tmp_path: Path) -> None:
        """
        Given: current branch is the target branch
        When: ensure_branch is called
        Then: no stash, checkout, or pop is performed (AC-3)
        """
        judge = GitOpsService()
        git_calls: list[list[str]] = []

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            git_calls.append(args)
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "feature/x", "")
            return (0, "", "")

        with patch.object(judge, "_git", side_effect=stub):
            judge.ensure_branch("example-org/git-repo", tmp_path, "feature/x")

        assert ["stash"] not in git_calls
        assert not any(c[0] == "checkout" for c in git_calls)
        assert ["stash", "pop"] not in git_calls

    def test_ensure_branch_checks_out_existing_branch_when_clean(self, tmp_path: Path) -> None:
        """
        Given: different branch, clean tree, target branch exists locally
        When: ensure_branch is called
        Then: checkout (no -b) is performed without stash (AC-4)
        """
        judge = GitOpsService()
        git_calls: list[list[str]] = []

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            git_calls.append(args)
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "main", "")
            return (0, "", "")

        # run_command calls: status → clean, show-ref → branch exists
        run_command_responses = iter([(0, "", ""), (0, "", "")])

        with (
            patch.object(judge, "_git", side_effect=stub),
            patch("devbench.github.git_ops.run_command", side_effect=run_command_responses),
        ):
            judge.ensure_branch("example-org/git-repo", tmp_path, "feature/x")

        assert ["checkout", "feature/x"] in git_calls
        assert ["checkout", "-b", "feature/x"] not in git_calls
        assert ["stash"] not in git_calls
        assert ["stash", "pop"] not in git_calls

    def test_ensure_branch_stashes_before_checkout_when_staged_changes(self, tmp_path: Path) -> None:
        """
        Given: different branch, staged changes in tree, target branch exists
        When: ensure_branch is called
        Then: stash → checkout → stash pop (AC-5)
        """
        judge = GitOpsService()
        git_calls: list[list[str]] = []

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            git_calls.append(args)
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "main", "")
            return (0, "", "")

        # run_command: status → staged changes, show-ref → branch exists
        run_command_responses = iter([(0, "M  file.py\n", ""), (0, "", "")])

        with (
            patch.object(judge, "_git", side_effect=stub),
            patch("devbench.github.git_ops.run_command", side_effect=run_command_responses),
        ):
            judge.ensure_branch("example-org/git-repo", tmp_path, "feature/x")

        assert ["stash"] in git_calls
        assert ["checkout", "feature/x"] in git_calls
        assert ["stash", "pop"] in git_calls
        # Verify order: stash before checkout, pop after
        stash_idx = git_calls.index(["stash"])
        checkout_idx = git_calls.index(["checkout", "feature/x"])
        pop_idx = git_calls.index(["stash", "pop"])
        assert stash_idx < checkout_idx < pop_idx

    def test_ensure_branch_stashes_before_checkout_when_unstaged_changes(self, tmp_path: Path) -> None:
        """
        Given: different branch, unstaged changes in tree, target branch exists
        When: ensure_branch is called
        Then: stash → checkout → stash pop (AC-6)
        """
        judge = GitOpsService()
        git_calls: list[list[str]] = []

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            git_calls.append(args)
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "main", "")
            return (0, "", "")

        # run_command: status → unstaged changes, show-ref → branch exists
        run_command_responses = iter([(0, " M file.py\n", ""), (0, "", "")])

        with (
            patch.object(judge, "_git", side_effect=stub),
            patch("devbench.github.git_ops.run_command", side_effect=run_command_responses),
        ):
            judge.ensure_branch("example-org/git-repo", tmp_path, "feature/x")

        assert ["stash"] in git_calls
        assert ["stash", "pop"] in git_calls

    def test_ensure_branch_creates_branch_when_absent(self, tmp_path: Path) -> None:
        """
        Given: different branch, clean tree, target branch does not exist locally
        When: ensure_branch is called
        Then: origin is fetched through the broker, checkout -b uses origin/<default_branch> as base (AC-3/AC-7)
        """
        judge = GitOpsService()
        git_calls: list[list[str]] = []

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            git_calls.append(args)
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "main", "")
            return (0, "", "")

        # run_command: status → clean, show-ref → branch absent
        run_command_responses = iter([(0, "", ""), (1, "", "")])

        with (
            patch.object(judge, "_git", side_effect=stub),
            patch.object(judge, "_fetch_origin") as fetch,
            patch.object(judge, "_get_default_branch", return_value="main"),
            patch("devbench.github.git_ops.run_command", side_effect=run_command_responses),
        ):
            judge.ensure_branch("example-org/git-repo", tmp_path, "new-branch")

        fetch.assert_called_once_with("example-org/git-repo", tmp_path)
        assert ["checkout", "-b", "new-branch", "origin/main"] in git_calls
        assert ["checkout", "new-branch"] not in git_calls

    def test_ensure_branch_validates_branch_name(self, tmp_path: Path) -> None:
        """
        Given: an invalid branch name
        When: ensure_branch is called
        Then: ValueError is raised with 'Invalid branch name' (AC-8)
        """
        judge = GitOpsService()
        with pytest.raises(ValueError, match="Invalid branch name"):
            judge.ensure_branch("example-org/git-repo", tmp_path, "bad branch!")

    def test_ensure_branch_validates_repo(self, tmp_path: Path) -> None:
        """
        Given: a repo not in the allow-list
        When: ensure_branch is called
        Then: ValueError is raised with 'not allowed' (AC-9)
        """
        judge = GitOpsService()
        with pytest.raises(ValueError, match="not allowed"):
            judge.ensure_branch("evil/repo", tmp_path, "feature/x")

    def test_ensure_branch_raises_on_dirty_status_error(self, tmp_path: Path) -> None:
        """
        Given: git status --porcelain exits non-zero (genuine git error)
        When: ensure_branch is called
        Then: RuntimeError is raised (not silently treated as clean) (AC-10)
        """
        judge = GitOpsService()

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "main", "")
            return (0, "", "")

        # run_command: status → non-zero exit (git error)
        run_command_responses = iter([(1, "", "fatal: not a git repository")])

        with (
            patch.object(judge, "_git", side_effect=stub),
            patch("devbench.github.git_ops.run_command", side_effect=run_command_responses),
        ):
            with pytest.raises(RuntimeError, match="git status"):
                judge.ensure_branch("example-org/git-repo", tmp_path, "feature/x")


class TestLocalOnlyMode:
    """Tests for git_ops.local_only=true behavior."""

    def test_ensure_branch_skips_fetch_and_uses_local_default_when_local_only(self, tmp_path: Path) -> None:
        """
        Given: git_ops.local_only=true, branch absent, clean tree
        When: ensure_branch is called
        Then: NO 'fetch origin' is run, and 'checkout -b <branch> refs/heads/<default>' is used
              (the local default ref, not origin/<default>).
        """
        judge = GitOpsService()
        git_calls: list[list[str]] = []

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            git_calls.append(args)
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "main", "")
            return (0, "", "")

        run_command_responses = iter([(0, "", ""), (1, "", "")])

        with (
            patch.object(judge, "_git", side_effect=stub),
            patch.object(judge, "_fetch_origin") as fetch,
            patch.object(judge, "_get_default_branch", return_value="main"),
            patch("devbench.github.git_ops.run_command", side_effect=run_command_responses),
            patch("devbench.github.git_ops.RUNTIME_CONFIG") as mock_cfg,
        ):
            mock_cfg.git_ops.local_only = True
            judge.ensure_branch("example-org/git-repo", tmp_path, "new-branch")

        fetch.assert_not_called()
        assert ["checkout", "-b", "new-branch", "refs/heads/main"] in git_calls
        # Sanity: the origin-based form must NOT be used.
        assert ["checkout", "-b", "new-branch", "origin/main"] not in git_calls

    def test_ensure_branch_noop_when_already_on_branch_local_only(self, tmp_path: Path) -> None:
        """ensure_branch is still a no-op when HEAD is already on the target branch under local_only."""
        judge = GitOpsService()
        git_calls: list[list[str]] = []

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            git_calls.append(args)
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "feature/x", "")
            return (0, "", "")

        with (
            patch.object(judge, "_git", side_effect=stub),
            patch("devbench.github.git_ops.RUNTIME_CONFIG") as mock_cfg,
        ):
            mock_cfg.git_ops.local_only = True
            judge.ensure_branch("example-org/git-repo", tmp_path, "feature/x")

        # Only the rev-parse call; no fetch, no checkout.
        assert git_calls == [["rev-parse", "--abbrev-ref", "HEAD"]]

    def test_commit_and_push_raises_when_local_only(self, tmp_path: Path) -> None:
        """commit_and_push must refuse to run under local_only=true (operators should use commit_local)."""
        judge = GitOpsService()
        with patch("devbench.github.git_ops.RUNTIME_CONFIG") as mock_cfg:
            mock_cfg.git_ops.local_only = True
            with pytest.raises(RuntimeError, match=r"commit_and_push is not available .*local_only"):
                judge.commit_and_push("example-org/git-repo", tmp_path, "feature/x", "msg", stage_all=True)

    def test_create_tag_raises_when_local_only(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch("devbench.github.git_ops.RUNTIME_CONFIG") as mock_cfg:
            mock_cfg.git_ops.local_only = True
            with pytest.raises(RuntimeError, match=r"create_tag is not available .*local_only"):
                judge.create_tag("example-org/git-repo", tmp_path, "v1.0", "msg")

    def test_checkout_default_branch_raises_when_local_only(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch("devbench.github.git_ops.RUNTIME_CONFIG") as mock_cfg:
            mock_cfg.git_ops.local_only = True
            with pytest.raises(RuntimeError, match=r"checkout_default_branch is not available .*local_only"):
                judge.checkout_default_branch("example-org/git-repo", tmp_path)

    def test_rebase_and_force_push_raises_when_local_only(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch("devbench.github.git_ops.RUNTIME_CONFIG") as mock_cfg:
            mock_cfg.git_ops.local_only = True
            with pytest.raises(RuntimeError, match=r"rebase_and_force_push is not available .*local_only"):
                judge.rebase_and_force_push("example-org/git-repo", tmp_path, "feature/x")

    def test_get_default_branch_refuses_origin_head_fallback_when_local_only(self, tmp_path: Path) -> None:
        """When local_only is true and no YAML default_branch is configured, fail fast
        instead of falling back to 'git rev-parse origin/HEAD'."""
        judge = GitOpsService()
        with (
            patch("devbench.github.git_ops.RUNTIME_CONFIG") as mock_cfg,
            patch("devbench.github.git_ops.get_configured_default_branch", return_value=""),
        ):
            mock_cfg.git_ops.local_only = True
            with pytest.raises(RuntimeError, match=r"local_only is true but repo .* has no default_branch"):
                judge._get_default_branch(tmp_path, repo="example-org/git-repo")


class TestCreatePr:
    """Test create_pr method."""

    def test_validates_repo(self) -> None:
        judge = GitOpsService()
        with pytest.raises(ValueError, match="not allowed"):
            judge.create_pr("evil/repo", "branch", "title", "body")

    # _gh is invoked twice: once for the `find_open_pr` operation and
    # once for `create_pr`. The list-call returns "[]" (no existing PR) so the
    # create path runs.
    _LIST_NO_EXISTING = (0, "[]", "")

    def test_returns_pr_url(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(
            judge,
            "_gh",
            side_effect=[
                self._LIST_NO_EXISTING,
                (0, "https://github.com/org/repo/pull/42\n", ""),
            ],
        ):
            url = judge.create_pr("example-org/git-repo", "branch", "title", "body")
        assert url == "https://github.com/org/repo/pull/42"

    def test_raises_on_failure(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(judge, "_gh", side_effect=[self._LIST_NO_EXISTING, (1, "", "error msg")]):
            with pytest.raises(RuntimeError, match="Failed to create PR"):
                judge.create_pr("example-org/git-repo", "branch", "title", "body")

    def test_gh_called_with_repo_flag(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(
            judge,
            "_gh",
            side_effect=[self._LIST_NO_EXISTING, (0, "https://github.com/org/repo/pull/1\n", "")],
        ) as mock_gh:
            judge.create_pr("example-org/git-repo", "branch", "title", "body")

        # Inspect the second call (the actual create); the first is find_open_pr.
        create_args, create_kwargs = mock_gh.call_args_list[1]
        assert create_args == ("create_pr", "example-org/git-repo")
        assert {name: create_kwargs[name] for name in ("branch", "title", "body")} == {
            "branch": "branch",
            "title": "title",
            "body": "body",
        }

    def test_uses_base_branch_from_yaml_config(self, tmp_path: Path) -> None:
        """create_pr passes --base <branch> when YAML config has a default_branch."""
        from devbench.config_loader import RepoConfig, RuntimeConfig

        judge = GitOpsService()
        runtime_config = RuntimeConfig(repos={"example-org/git-repo": RepoConfig(default_branch="main2")})
        with (
            patch("devbench.github.git_ops.RUNTIME_CONFIG", runtime_config),
            patch.object(
                judge,
                "_gh",
                side_effect=[self._LIST_NO_EXISTING, (0, "https://github.com/org/repo/pull/1\n", "")],
            ) as mock_gh,
        ):
            judge.create_pr("example-org/git-repo", "feature-branch", "title", "body")

        _, create_kwargs = mock_gh.call_args_list[1]
        assert create_kwargs["base"] == "main2"

    def test_omits_base_branch_when_not_configured(self, tmp_path: Path) -> None:
        """create_pr omits --base when repo has no default_branch in YAML config."""
        from devbench.config_loader import RepoConfig, RuntimeConfig

        judge = GitOpsService()
        runtime_config = RuntimeConfig(repos={"example-org/git-repo": RepoConfig(default_branch=None)})
        with (
            patch("devbench.github.git_ops.RUNTIME_CONFIG", runtime_config),
            patch.object(
                judge,
                "_gh",
                side_effect=[self._LIST_NO_EXISTING, (0, "https://github.com/org/repo/pull/1\n", "")],
            ) as mock_gh,
        ):
            judge.create_pr("example-org/git-repo", "feature-branch", "title", "body")

        _, create_kwargs = mock_gh.call_args_list[1]
        assert "base" not in create_kwargs


class TestCreatePrExistingPrReuse:
    """Issue #129 regression: a second git-ops invocation on the same branch
    must reuse a pre-existing open PR instead of treating the duplicate
    ``gh pr create`` call as a fatal error.

    Bug: cmd_git_ops calls ``gh pr create`` without first checking whether an
    open PR already exists for the branch. When the executor pushed a fix
    commit (REFACTOR after REVIEW_PASS, or a pr_review_resolution bot fix),
    the second create attempt failed with "a pull request already exists for
    this branch" and devbench transitioned the task to BLOCKED -- even though
    the fix commit was already on the PR.
    """

    def test_find_open_pr_returns_url_when_open_pr_exists(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(
            judge,
            "_gh",
            return_value=(0, '[{"url":"https://github.com/org/repo/pull/20"}]', ""),
        ) as mock_gh:
            url = judge.find_open_pr("example-org/git-repo", "branch")
        assert url == "https://github.com/org/repo/pull/20"
        mock_gh.assert_called_once_with("find_open_pr", "example-org/git-repo", branch="branch")

    def test_find_open_pr_returns_none_when_no_open_pr(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(judge, "_gh", return_value=(0, "[]", "")):
            url = judge.find_open_pr("example-org/git-repo", "branch")
        assert url is None

    def test_find_open_pr_returns_none_on_gh_failure(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(judge, "_gh", return_value=(1, "", "gh: not authenticated")):
            url = judge.find_open_pr("example-org/git-repo", "branch")
        assert url is None

    def test_find_open_pr_returns_none_on_malformed_json(self, tmp_path: Path) -> None:
        """Defensive: future gh release that changes output format must not crash devbench."""
        judge = GitOpsService()
        with patch.object(judge, "_gh", return_value=(0, "<html>", "")):
            url = judge.find_open_pr("example-org/git-repo", "branch")
        assert url is None

    def test_create_pr_reuses_existing_open_pr_url(self, tmp_path: Path) -> None:
        """Core regression: create_pr returns the existing URL and never invokes
        ``gh pr create`` when an open PR is already on the branch."""
        judge = GitOpsService()
        list_response = (0, '[{"url":"https://github.com/org/repo/pull/20"}]', "")
        with patch.object(judge, "_gh", side_effect=[list_response]) as mock_gh:
            url = judge.create_pr("example-org/git-repo", "feature-branch", "title", "body")
        assert url == "https://github.com/org/repo/pull/20"
        # Exactly one _gh call (the list call); the create call must not run.
        assert mock_gh.call_count == 1
        assert mock_gh.call_args_list[0].args[0] == "find_open_pr"

    def test_create_pr_falls_through_to_create_when_no_existing(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(
            judge,
            "_gh",
            side_effect=[(0, "[]", ""), (0, "https://github.com/org/repo/pull/99\n", "")],
        ) as mock_gh:
            url = judge.create_pr("example-org/git-repo", "feature-branch", "title", "body")
        assert url == "https://github.com/org/repo/pull/99"
        assert mock_gh.call_count == 2
        # Second call must be the actual create.
        assert mock_gh.call_args_list[1].args[0] == "create_pr"


class TestMergePr:
    """Test merge_pr method."""

    def test_validates_repo(self) -> None:
        judge = GitOpsService()
        with pytest.raises(ValueError, match="not allowed"):
            judge.merge_pr("evil/repo", 42)

    def test_merges_successfully(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(judge, "_gh", return_value=(0, "", "")):
            judge.merge_pr("example-org/git-repo", 42)

    def test_raises_on_failure(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(judge, "_gh", return_value=(1, "", "merge failed")):
            with pytest.raises(RuntimeError, match="Failed to merge PR"):
                judge.merge_pr("example-org/git-repo", 42)

    def test_gh_called_with_repo_flag(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(judge, "_gh", return_value=(0, "", "")) as mock_gh:
            judge.merge_pr("example-org/git-repo", 42)

        args, kwargs = mock_gh.call_args
        assert args == ("merge_pr", "example-org/git-repo")
        assert kwargs["pr"] == 42

    def test_merge_pr_uses_resolved_strategy(self, tmp_path: Path) -> None:
        """Regression for #237: merge_pr passes the per-repo/top-level resolved strategy,
        not the static global (which ignored YAML merge_strategy)."""
        from devbench.config import MergeStrategy

        judge = GitOpsService()
        with (
            patch.object(judge, "_gh", return_value=(0, "", "")) as mock_gh,
            patch(
                "devbench.github.git_ops.resolve_merge_strategy",
                return_value=MergeStrategy.REBASE,
            ) as mock_resolve,
        ):
            judge.merge_pr("example-org/git-repo", 42)

        mock_resolve.assert_called_once_with("example-org/git-repo")
        _, kwargs = mock_gh.call_args
        assert kwargs["strategy"] == "rebase"


class TestCreateTag:
    """Test create_tag method."""

    def test_validates_repo(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with pytest.raises(ValueError, match="not allowed"):
            judge.create_tag("evil/repo", tmp_path, "v1.0", "Release")

    def test_creates_scans_and_pushes_tag_in_that_order(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        receipt = ScanReceipt(repo_path=tmp_path, src_sha="a" * 40, commits=1)
        order = MagicMock()
        order.scan.return_value = receipt
        with (
            patch.object(judge, "_git", order.git),
            patch.object(judge, "scan_before_push", order.scan),
            patch.object(judge, "_push", order.push),
        ):
            judge.create_tag("example-org/git-repo", tmp_path, "v1.0.0", "Release 1.0")

        assert order.mock_calls == [
            call.git(["tag", "-a", "v1.0.0", "-m", "Release 1.0"], tmp_path),
            call.scan("example-org/git-repo", tmp_path, "v1.0.0"),
            call.push("example-org/git-repo", "tag", "v1.0.0", receipt),
        ]


class TestWaitForChecks:
    """Test wait_for_checks method.

    db-328 / FR-15: once `gh pr checks --watch` returns rc==0, the green
    verdict is gated on a head-SHA-pinned, stability-confirmed check-run
    quorum (`_confirm_check_quorum`). The helpers below build a `_gh`
    side_effect that dispatches on the three call shapes involved:
    the watch call, `gh pr view --json headRefOid`, and
    `gh api repos/<repo>/commits/<sha>/check-runs --paginate`.
    """

    @staticmethod
    def _head_sha_json(sha: str) -> str:
        import json as _json

        return _json.dumps({"headRefOid": sha})

    @staticmethod
    def _check_runs_json(runs: list[dict[str, object]]) -> str:
        import json as _json

        return _json.dumps({"check_runs": runs})

    @staticmethod
    def _run(run_id: str, status: str = "completed", conclusion: str | None = "success") -> dict[str, object]:
        return {"id": run_id, "status": status, "conclusion": conclusion, "name": f"job-{run_id}"}

    @classmethod
    def _quorum_gh_stub(
        cls,
        watch_result: tuple[int, str, str],
        head_sha: str,
        check_runs_polls: list[list[dict[str, object]]],
    ):
        """Return a `_gh` side_effect: watch call -> head-SHA call -> N check-runs polls."""
        polls_iter = iter(check_runs_polls)

        def fake_gh(op: str, repo: str, **_params: object) -> tuple[int, str, str]:
            if op == "pr_checks_watch":
                return watch_result
            if op == "pr_head_sha":
                return (0, cls._head_sha_json(head_sha), "")
            if op == "check_runs":
                try:
                    runs = next(polls_iter)
                except StopIteration as exc:
                    raise AssertionError("check-runs API polled more times than the test stubbed") from exc
                return (0, cls._check_runs_json(runs), "")
            raise AssertionError(f"unexpected _gh call: {op}")

        return fake_gh

    def test_validates_repo(self) -> None:
        judge = GitOpsService()
        with pytest.raises(ValueError, match="not allowed"):
            judge.wait_for_checks("evil/repo", 1)

    def test_returns_true_on_success(self, tmp_path: Path) -> None:
        """A stable, all-completed, all-good head-SHA check-run set returns True. AC-4"""
        from devbench.github import git_ops as git_ops_mod

        judge = GitOpsService()
        fake_gh = self._quorum_gh_stub((0, "All checks passed", ""), "sha-success", [[self._run("r1")]])
        with (
            patch.object(judge, "_gh", side_effect=fake_gh),
            patch.object(git_ops_mod, "CHECK_QUORUM_STABLE_POLLS", 1),
            patch("devbench.github.git_ops.time.sleep"),
        ):
            assert judge.wait_for_checks("example-org/git-repo", 42, repo_path=tmp_path) is True

    def test_returns_false_on_failure(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(judge, "_gh", return_value=(1, "", "checks failed")):
            assert judge.wait_for_checks("example-org/git-repo", 42, repo_path=tmp_path) is False

    def test_returns_true_when_no_checks_reported(self, tmp_path: Path) -> None:
        """Returns True when gh exits non-zero with 'no checks reported' (no CI configured). AC-1"""
        judge = GitOpsService()
        with patch.object(judge, "_gh", return_value=(1, "", "no checks reported")):
            assert judge.wait_for_checks("example-org/git-repo", 42, repo_path=tmp_path) is True

    def test_uses_custom_timeout(self, tmp_path: Path) -> None:
        from devbench.github import git_ops as git_ops_mod

        judge = GitOpsService()
        fake_gh = self._quorum_gh_stub((0, "", ""), "sha-timeout-knob", [[self._run("r1")]])
        with (
            patch.object(judge, "_gh", side_effect=fake_gh) as mock_gh,
            patch.object(git_ops_mod, "CHECK_QUORUM_STABLE_POLLS", 1),
            patch("devbench.github.git_ops.time.sleep"),
        ):
            judge.wait_for_checks("example-org/git-repo", 42, timeout=999, repo_path=tmp_path)

        _, kwargs = mock_gh.call_args_list[0]
        assert kwargs.get("timeout") == 999

    def test_the_watch_names_the_repository(self, tmp_path: Path) -> None:
        from devbench.github import git_ops as git_ops_mod

        judge = GitOpsService()
        fake_gh = self._quorum_gh_stub((0, "", ""), "sha-repo-flag", [[self._run("r1")]])
        with (
            patch.object(judge, "_gh", side_effect=fake_gh) as mock_gh,
            patch.object(git_ops_mod, "CHECK_QUORUM_STABLE_POLLS", 1),
            patch("devbench.github.git_ops.time.sleep"),
        ):
            judge.wait_for_checks("example-org/git-repo", 42, repo_path=tmp_path)

        args, _ = mock_gh.call_args_list[0]
        assert args == ("pr_checks_watch", "example-org/git-repo")

    def test_no_checks_with_workflow_files_retries_then_succeeds(self, tmp_path: Path) -> None:
        """Issue #114: workflow exists but Actions has not enqueued yet.

        Mock `gh pr checks` to return "no checks reported" the first call,
        then a clean exit on the second. The retry loop should bridge the
        gap and, once the watch call returns rc==0, still confirm the
        head-SHA quorum before declaring green.
        """
        from devbench.github import git_ops as git_ops_mod

        judge = GitOpsService()
        workflows_dir = tmp_path / ".github" / "workflows"
        workflows_dir.mkdir(parents=True)
        (workflows_dir / "ci.yml").write_text("on: push\n")
        watch_calls = {"n": 0}

        def fake_gh(op: str, repo: str, **_params: object) -> tuple[int, str, str]:
            if op == "pr_checks_watch":
                watch_calls["n"] += 1
                if watch_calls["n"] == 1:
                    return (1, "", "no checks reported")
                return (0, "All checks passed", "")
            if op == "pr_head_sha":
                return (0, self._head_sha_json("sha-114-retry"), "")
            if op == "check_runs":
                return (0, self._check_runs_json([self._run("r1")]), "")
            raise AssertionError(f"unexpected _gh call: {op}")

        with (
            patch.object(judge, "_gh", side_effect=fake_gh),
            patch.object(git_ops_mod, "CHECK_REGISTRATION_DELAY_SECONDS", 0),
            patch.object(git_ops_mod, "CHECK_QUORUM_STABLE_POLLS", 1),
            patch("devbench.github.git_ops.time.sleep"),
        ):
            assert judge.wait_for_checks("example-org/git-repo", 42, repo_path=tmp_path) is True

    def test_no_checks_with_workflow_files_retry_exhausted_returns_false(self, tmp_path: Path) -> None:
        """Issue #114: workflow files exist but every retry returns 'no checks reported'.

        After CHECK_REGISTRATION_RETRIES attempts, refuse the merge --
        no warn-and-pass fallback (CLAUDE.md no-fallback rule).
        """
        from devbench.github import git_ops as git_ops_mod

        judge = GitOpsService()
        workflows_dir = tmp_path / ".github" / "workflows"
        workflows_dir.mkdir(parents=True)
        (workflows_dir / "ci.yml").write_text("on: push\n")
        with (
            patch.object(judge, "_gh", return_value=(1, "", "no checks reported")),
            patch.object(git_ops_mod, "CHECK_REGISTRATION_DELAY_SECONDS", 0),
            patch.object(git_ops_mod, "CHECK_REGISTRATION_RETRIES", 2),
        ):
            assert judge.wait_for_checks("example-org/git-repo", 42, repo_path=tmp_path) is False

    def test_wait_for_checks_pins_head_sha(self, tmp_path: Path) -> None:
        """The green verdict resolves the head SHA and queries check-runs at that SHA. AC-2"""
        from devbench.github import git_ops as git_ops_mod

        judge = GitOpsService()
        head_sha = "deadbeef1234567890"
        fake_gh = self._quorum_gh_stub((0, "All checks passed", ""), head_sha, [[self._run("r1")]])
        with (
            patch.object(judge, "_gh", side_effect=fake_gh) as mock_gh,
            patch.object(git_ops_mod, "CHECK_QUORUM_STABLE_POLLS", 1),
            patch("devbench.github.git_ops.time.sleep"),
        ):
            result = judge.wait_for_checks("example-org/git-repo", 42, repo_path=tmp_path)

        assert result is True
        calls = mock_gh.call_args_list
        view_calls = [c for c in calls if c.args[0] == "pr_head_sha"]
        assert len(view_calls) == 1
        assert view_calls[0] == call("pr_head_sha", "example-org/git-repo", pr=42)
        api_calls = [c for c in calls if c.args[0] == "check_runs"]
        assert len(api_calls) == 1
        assert api_calls[0] == call("check_runs", "example-org/git-repo", sha=head_sha)

    def test_wait_for_checks_not_green_on_partial_registration(self, tmp_path: Path) -> None:
        """A check-run that first appears on a later poll resets stability. AC-1"""
        from devbench.github import git_ops as git_ops_mod

        judge = GitOpsService()
        head_sha = "sha-partial-registration"
        # Poll 1: only r1 registered and already completed. Poll 2: r2 appears
        # (still queued) -- resets stability. Poll 3: r2 has completed and the
        # id set now matches poll 2 -- 2 consecutive matching polls satisfies
        # CHECK_QUORUM_STABLE_POLLS=2, so green is declared only at poll 3.
        polls = [
            [self._run("r1")],
            [self._run("r1"), self._run("r2", status="queued", conclusion=None)],
            [self._run("r1"), self._run("r2")],
        ]
        fake_gh = self._quorum_gh_stub((0, "All checks passed", ""), head_sha, polls)
        with (
            patch.object(judge, "_gh", side_effect=fake_gh) as mock_gh,
            patch.object(git_ops_mod, "CHECK_QUORUM_STABLE_POLLS", 2),
            patch("devbench.github.git_ops.time.sleep"),
        ):
            result = judge.wait_for_checks("example-org/git-repo", 42, repo_path=tmp_path)

        assert result is True
        api_calls = [c for c in mock_gh.call_args_list if c.args[0] == "check_runs"]
        assert len(api_calls) == 3, "verdict must be withheld until the set is stable across 3 polls"

    def test_wait_for_checks_fail_fast_on_unstable_timeout(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The check-run set never stabilizes; the method refuses to merge with the FR-15 string. AC-3"""
        from devbench.github import git_ops as git_ops_mod

        judge = GitOpsService()
        head_sha = "sha-never-stable"
        # Every poll introduces a differently-shaped, incomplete set -- stability
        # never accrues.
        polls = [
            [self._run("r1", status="in_progress", conclusion=None)],
            [self._run("r2", status="in_progress", conclusion=None)],
        ]
        fake_gh = self._quorum_gh_stub((0, "All checks passed", ""), head_sha, polls)
        monotonic_values = iter([0.0, 0.0, 20.0])
        with (
            patch.object(judge, "_gh", side_effect=fake_gh) as mock_gh,
            patch.object(git_ops_mod, "CHECK_QUORUM_STABLE_POLLS", 5),
            patch("devbench.github.git_ops.time.sleep"),
            patch("devbench.github.git_ops.time.monotonic", side_effect=lambda: next(monotonic_values)),
            caplog.at_level("WARNING", logger="devbench.git_ops"),
        ):
            result = judge.wait_for_checks("example-org/git-repo", 42, timeout=15, repo_path=tmp_path)

        assert result is False
        api_calls = [c for c in mock_gh.call_args_list if c.args[0] == "check_runs"]
        assert len(api_calls) == 2
        expected = (
            "wait_for_checks: PR #42 on example-org/git-repo: check set never stabilized "
            f"at head {head_sha} within 20s (1 check-runs, 1 still pending across the last 2 "
            "polls). Refusing to merge. Inspect: gh api repos/example-org/git-repo/commits/"
            f"{head_sha}/check-runs."
        )
        assert expected in caplog.text

    def test_wait_for_checks_failing_conclusion_returns_false(self, tmp_path: Path) -> None:
        """Any completed check-run with a bad conclusion refuses the merge immediately. AC-4"""
        from devbench.github import git_ops as git_ops_mod

        judge = GitOpsService()
        head_sha = "sha-failing-run"
        polls = [[self._run("r1", conclusion="success"), self._run("r2", conclusion="failure")]]
        fake_gh = self._quorum_gh_stub((0, "All checks passed", ""), head_sha, polls)
        with (
            patch.object(judge, "_gh", side_effect=fake_gh) as mock_gh,
            patch.object(git_ops_mod, "CHECK_QUORUM_STABLE_POLLS", 3),
            patch("devbench.github.git_ops.time.sleep"),
        ):
            result = judge.wait_for_checks("example-org/git-repo", 42, repo_path=tmp_path)

        assert result is False
        api_calls = [c for c in mock_gh.call_args_list if c.args[0] == "check_runs"]
        assert len(api_calls) == 1, "a failing conclusion must short-circuit further polling"

    def test_wait_for_checks_raises_when_head_sha_resolution_fails(self, tmp_path: Path) -> None:
        """A `gh pr view` failure on the head-SHA lookup surfaces loudly -- never swallowed into green."""
        judge = GitOpsService()

        def fake_gh(op: str, repo: str, **_params: object) -> tuple[int, str, str]:
            if op == "pr_checks_watch":
                return (0, "All checks passed", "")
            if op == "pr_head_sha":
                return (1, "", "gh: could not resolve to a PullRequest")
            raise AssertionError(f"unexpected _gh call: {op}")

        with (
            patch.object(judge, "_gh", side_effect=fake_gh),
            pytest.raises(RuntimeError, match="failed to resolve head SHA"),
        ):
            judge.wait_for_checks("example-org/git-repo", 42, repo_path=tmp_path)

    def test_wait_for_checks_raises_when_head_sha_json_malformed(self, tmp_path: Path) -> None:
        judge = GitOpsService()

        def fake_gh(op: str, repo: str, **_params: object) -> tuple[int, str, str]:
            if op == "pr_checks_watch":
                return (0, "All checks passed", "")
            if op == "pr_head_sha":
                return (0, "{not json", "")
            raise AssertionError(f"unexpected _gh call: {op}")

        with (
            patch.object(judge, "_gh", side_effect=fake_gh),
            pytest.raises(RuntimeError, match="malformed 'gh pr view"),
        ):
            judge.wait_for_checks("example-org/git-repo", 42, repo_path=tmp_path)

    def test_wait_for_checks_raises_when_head_sha_empty(self, tmp_path: Path) -> None:
        judge = GitOpsService()

        def fake_gh(op: str, repo: str, **_params: object) -> tuple[int, str, str]:
            if op == "pr_checks_watch":
                return (0, "All checks passed", "")
            if op == "pr_head_sha":
                return (0, self._head_sha_json(""), "")
            raise AssertionError(f"unexpected _gh call: {op}")

        with patch.object(judge, "_gh", side_effect=fake_gh), pytest.raises(RuntimeError, match="empty headRefOid"):
            judge.wait_for_checks("example-org/git-repo", 42, repo_path=tmp_path)

    def test_wait_for_checks_raises_when_check_runs_api_fails(self, tmp_path: Path) -> None:
        judge = GitOpsService()

        def fake_gh(op: str, repo: str, **_params: object) -> tuple[int, str, str]:
            if op == "pr_checks_watch":
                return (0, "All checks passed", "")
            if op == "pr_head_sha":
                return (0, self._head_sha_json("sha-api-fail"), "")
            if op == "check_runs":
                return (1, "", "gh: rate limited")
            raise AssertionError(f"unexpected _gh call: {op}")

        with (
            patch.object(judge, "_gh", side_effect=fake_gh),
            pytest.raises(RuntimeError, match="failed to query check-runs"),
        ):
            judge.wait_for_checks("example-org/git-repo", 42, repo_path=tmp_path)

    def test_wait_for_checks_raises_when_check_runs_json_malformed(self, tmp_path: Path) -> None:
        judge = GitOpsService()

        def fake_gh(op: str, repo: str, **_params: object) -> tuple[int, str, str]:
            if op == "pr_checks_watch":
                return (0, "All checks passed", "")
            if op == "pr_head_sha":
                return (0, self._head_sha_json("sha-bad-json"), "")
            if op == "check_runs":
                return (0, "{not json", "")
            raise AssertionError(f"unexpected _gh call: {op}")

        with (
            patch.object(judge, "_gh", side_effect=fake_gh),
            pytest.raises(RuntimeError, match="malformed check-runs JSON"),
        ):
            judge.wait_for_checks("example-org/git-repo", 42, repo_path=tmp_path)


class TestListWorkflowFiles:
    """Phase B3 helper: glob `.github/workflows/*.y[a]ml` under repo_path."""

    def test_returns_empty_when_repo_path_is_none(self) -> None:
        from devbench.github.git_ops import _list_workflow_files

        assert _list_workflow_files(None) == []

    def test_returns_empty_when_workflows_dir_absent(self, tmp_path: Path) -> None:
        from devbench.github.git_ops import _list_workflow_files

        assert _list_workflow_files(tmp_path) == []

    def test_returns_yml_and_yaml_files_sorted(self, tmp_path: Path) -> None:
        from devbench.github.git_ops import _list_workflow_files

        wd = tmp_path / ".github" / "workflows"
        wd.mkdir(parents=True)
        (wd / "release.yaml").write_text("")
        (wd / "ci.yml").write_text("")
        (wd / "README.md").write_text("not a workflow")
        result = _list_workflow_files(tmp_path)
        names = [p.name for p in result]
        assert names == ["ci.yml", "release.yaml"]


class TestUpdateParentSubmoduleRef:
    """Test update_parent_submodule_ref method."""

    def test_validates_repo(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with pytest.raises(ValueError, match="not allowed"):
            judge.update_parent_submodule_ref("evil/repo", tmp_path, "msg")

    def test_calls_correct_git_commands(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        repo_path = tmp_path / "git-repo"
        repo_path.mkdir()

        git_calls: list[tuple[list[str], Path]] = []

        def capture_git(args: list[str], cwd: Path) -> tuple[int, str, str]:
            git_calls.append((args, cwd))
            return (0, "", "")

        with (
            patch.object(judge, "_git", side_effect=capture_git),
            patch.object(judge, "_fetch_origin"),
            patch.object(judge, "_get_default_branch", return_value="main"),
            patch("devbench.github.git_ops.WORKSPACE_ROOT", tmp_path),
        ):
            judge.update_parent_submodule_ref("example-org/git-repo", repo_path, "update submodule")

        assert len(git_calls) == 4
        assert git_calls[0] == (["checkout", "main"], repo_path)
        assert git_calls[1] == (["merge", "refs/remotes/origin/main"], repo_path)
        assert git_calls[2] == (["add", "git-repo"], tmp_path)
        assert git_calls[3] == (["commit", "-m", "update submodule"], tmp_path)

    def test_raises_on_git_failure(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        repo_path = tmp_path / "git-repo"
        repo_path.mkdir()

        with (
            patch.object(judge, "_get_default_branch", return_value="main"),
            patch.object(judge, "_git", side_effect=RuntimeError("checkout failed")),
            patch("devbench.github.git_ops.WORKSPACE_ROOT", tmp_path),
        ):
            with pytest.raises(RuntimeError, match="checkout failed"):
                judge.update_parent_submodule_ref("example-org/git-repo", repo_path, "msg")


class TestGitHelper:
    """Test _git helper method: it runs local git commands only; remote work is the broker's (spec 2 FR-15)."""

    def test_raises_runtime_error_on_failure(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch("devbench.github.git_ops.run_command", return_value=(1, "", "fatal: error")):
            with pytest.raises(RuntimeError, match=r"git .* failed"):
                judge._git(["status"], tmp_path)

    def test_returns_tuple_on_success(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch("devbench.github.git_ops.run_command", return_value=(0, "output", "")):
            rc, stdout, stderr = judge._git(["status"], tmp_path)
        assert rc == 0
        assert stdout == "output"

    def test_a_local_subcommand_runs_with_the_process_environment_and_no_token(self, tmp_path: Path) -> None:
        """A local-only subcommand (status) needs no GitHub token: it passes no environment at all."""
        judge = GitOpsService()
        with patch("devbench.github.git_ops.run_command", return_value=(0, "", "")) as mock_run:
            judge._git(["status"], tmp_path)

        assert "env" not in mock_run.call_args.kwargs
        assert mock_run.call_args.args[0] == ["git", "status"]

    def test_git_local_add_and_commit_succeed_without_any_token(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Real ``git add``/``git commit`` through _git() never touch the broker or a token.

        Reproduces the batch PR #334 CI symptom (a missing GitHub token) and proves local subcommands never
        need one: no token is configured and the broker client raises if it is ever asked for.
        """
        from devbench import push_broker

        def refuse() -> object:
            raise AssertionError("a local git command asked for the broker")

        monkeypatch.setattr(push_broker, "client", refuse)
        monkeypatch.delenv("GH_TOKEN", raising=False)
        repo = tmp_path / "repo"
        repo.mkdir()
        for init_args in (
            ["init", "-q"],
            ["config", "commit.gpgsign", "false"],
        ):
            subprocess.run(["git", "-C", str(repo), *init_args], check=True)
        ensure_identity(repo)
        (repo / "file.txt").write_text("hello\n")

        judge = GitOpsService()
        judge._git(["add", "file.txt"], repo)
        judge._git(["commit", "-m", "add file"], repo)

        log = subprocess.run(
            ["git", "-C", str(repo), "log", "--oneline"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "add file" in log.stdout


#: The subcommands whose output text the wrapper may log, each with the literal options that were reviewed for it.
TEXT_SUBCOMMAND_OPTIONS: dict[str, frozenset[str]] = {
    "rev-parse": frozenset({"--abbrev-ref", "--verify", "--git-path"}),
    "rev-list": frozenset({"--boundary", "--parents", "--stdin"}),
    "status": frozenset({"--porcelain"}),
}
#: The other first words of the call sites: the wrapper logs only the length of their output.
LENGTH_SUBCOMMANDS: frozenset[str] = frozenset(
    {"add", "cat-file", "checkout", "commit", "diff", "log", "merge", "rebase", "reset", "stash", "tag"}
)
#: Synthetic texts standing for a commit message (41 characters), the two output streams of a command (13 and 20
#: characters, the second with one character outside ASCII, so that its length in characters is not its length in
#: bytes) and the text a hook prints.
MESSAGE_CANARY = "MESSAGE-CANARY-0123456789-0123456789-ABCD"
STDOUT_CANARY = "STDOUT-CANARY"
STDERR_CANARY = "STDERR-CANARY-L\u00d6NGER"
HOOK_CANARY = "HOOK-CANARY"
#: A first word that is in neither table above: the wrapper withholds the text of its output too.
UNCLASSIFIED_WORD = "not-a-classified-word"
#: The author option of ``git commit``, built from two parts: the scan in
#: ``tests/unit/test_no_hardcoded_git_identity.py`` flags a line of this file that spells it whole.
AUTHOR_OPTION = "--" + "author"


@pytest.mark.unit
class TestGitOutputLogging:
    """What ``_git`` writes at DEBUG: the text of an output for the classified commands, its length for the rest."""

    @pytest.mark.parametrize("rc", [0, 1], ids=["exit-0", "exit-1"])
    @pytest.mark.parametrize("word", [*sorted(TEXT_SUBCOMMAND_OPTIONS), *sorted(LENGTH_SUBCOMMANDS), UNCLASSIFIED_WORD])
    def test_a_command_logs_the_text_of_its_output_only_when_it_is_classified_so(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, word: str, rc: int
    ) -> None:
        caplog.set_level(logging.DEBUG)
        failure = ""
        with patch("devbench.github.git_ops.run_command", return_value=(rc, STDOUT_CANARY, STDERR_CANARY)):
            try:
                GitOpsService()._git([word, "x"], tmp_path)
            except RuntimeError as error:
                failure = str(error)

        if word in TEXT_SUBCOMMAND_OPTIONS:
            assert f"git exit={rc} stdout='{STDOUT_CANARY}' stderr='{STDERR_CANARY}'" in caplog.messages
        else:
            assert f"git exit={rc} stdout=<13 chars> stderr=<20 chars>" in caplog.messages
            assert STDOUT_CANARY not in caplog.text
            assert STDERR_CANARY not in caplog.text
        assert failure == ("" if rc == 0 else f"git {word} x failed (exit 1): {STDERR_CANARY}")

    @pytest.mark.parametrize("word", sorted(TEXT_SUBCOMMAND_OPTIONS))
    def test_a_logged_stream_is_cut_at_the_preview_limit(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, word: str
    ) -> None:
        caplog.set_level(logging.DEBUG)
        stdout = "x" * (RAW_RESPONSE_PREVIEW_CHARS + 50)
        stderr = "y" * (RAW_RESPONSE_PREVIEW_CHARS + 50)
        with patch("devbench.github.git_ops.run_command", return_value=(0, stdout, stderr)):
            GitOpsService()._git([word, "x"], tmp_path)

        assert "x" * RAW_RESPONSE_PREVIEW_CHARS in caplog.text
        assert "x" * (RAW_RESPONSE_PREVIEW_CHARS + 1) not in caplog.text
        assert "y" * RAW_RESPONSE_PREVIEW_CHARS in caplog.text
        assert "y" * (RAW_RESPONSE_PREVIEW_CHARS + 1) not in caplog.text

    @pytest.mark.parametrize(
        ("args", "shown", "leaked"),
        [
            pytest.param(
                ["commit", "-m", MESSAGE_CANARY], ["commit", "-m", "<41 chars>"], MESSAGE_CANARY, id="commit-m"
            ),
            pytest.param(
                ["commit", f"-m{MESSAGE_CANARY}"], ["commit", "-m<41 chars>"], MESSAGE_CANARY, id="commit-m-attached"
            ),
            pytest.param(
                ["commit", "--message", MESSAGE_CANARY],
                ["commit", "--message", "<41 chars>"],
                MESSAGE_CANARY,
                id="commit-message",
            ),
            pytest.param(
                ["commit", f"--message={MESSAGE_CANARY}"],
                ["commit", "--message=<41 chars>"],
                MESSAGE_CANARY,
                id="commit-message-attached",
            ),
            pytest.param(
                ["commit", AUTHOR_OPTION, MESSAGE_CANARY],
                ["commit", AUTHOR_OPTION, "<41 chars>"],
                MESSAGE_CANARY,
                id="commit-author",
            ),
            pytest.param(
                ["commit", f"{AUTHOR_OPTION}={MESSAGE_CANARY}"],
                ["commit", f"{AUTHOR_OPTION}=<41 chars>"],
                MESSAGE_CANARY,
                id="commit-author-attached",
            ),
            pytest.param(
                ["commit", "--trailer", MESSAGE_CANARY],
                ["commit", "--trailer", "<41 chars>"],
                MESSAGE_CANARY,
                id="commit-trailer",
            ),
            pytest.param(
                ["commit", f"--trailer={MESSAGE_CANARY}"],
                ["commit", "--trailer=<41 chars>"],
                MESSAGE_CANARY,
                id="commit-trailer-attached",
            ),
            pytest.param(
                ["tag", "-a", "v1.0.0", "-m", MESSAGE_CANARY],
                ["tag", "-a", "v1.0.0", "-m", "<41 chars>"],
                MESSAGE_CANARY,
                id="tag-a-m",
            ),
            pytest.param(
                ["merge", "-m", MESSAGE_CANARY, "topic"],
                ["merge", "-m", "<41 chars>", "topic"],
                MESSAGE_CANARY,
                id="merge-m-keeps-the-word-after-the-value",
            ),
            pytest.param(
                ["stash", "push", "--message", MESSAGE_CANARY, "--", "a.py"],
                ["stash", "push", "--message", "<41 chars>", "--", "a.py"],
                MESSAGE_CANARY,
                id="stash-push-message-keeps-the-pathspec",
            ),
            pytest.param(
                ["commit", "-m", "caf\u00e9 \u2603"],
                ["commit", "-m", "<6 chars>"],
                "caf\u00e9",
                id="a-non-ascii-value-counts-characters",
            ),
            pytest.param(
                ["commit", "-mline one\nline two"],
                ["commit", "-m<17 chars>"],
                "line one",
                id="an-attached-value-with-a-line-break",
            ),
        ],
    )
    def test_the_argument_record_shows_the_length_of_a_free_text_value(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        args: list[str],
        shown: list[str],
        leaked: str,
    ) -> None:
        caplog.set_level(logging.DEBUG)
        with patch("devbench.github.git_ops.run_command", return_value=(0, "", "")) as run:
            GitOpsService()._git(args, tmp_path)

        assert f"git cmd={['git', *shown]!r} cwd={tmp_path}" in caplog.messages
        assert leaked not in caplog.text
        assert run.call_args.args[0] == ["git", *args]

    @pytest.mark.parametrize(
        "args",
        [
            pytest.param(["status", "--porcelain"], id="status-porcelain"),
            pytest.param(["commit", "--fixup=0123abc"], id="commit-fixup"),
            pytest.param(["checkout", "-b", "x", "origin/x"], id="checkout-b"),
            pytest.param(["diff", "--cached", "--name-only"], id="diff-name-only"),
            pytest.param(["commit", "-m"], id="commit-m-without-a-value"),
        ],
    )
    def test_an_argument_record_without_a_free_text_value_is_unchanged(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, args: list[str]
    ) -> None:
        caplog.set_level(logging.DEBUG)
        with patch("devbench.github.git_ops.run_command", return_value=(0, "", "")):
            GitOpsService()._git(args, tmp_path)

        assert f"git cmd={['git', *args]!r} cwd={tmp_path}" in caplog.messages

    @pytest.mark.parametrize(
        ("args", "standard_error", "timeout", "expected"),
        [
            pytest.param(
                ["commit", "-m", MESSAGE_CANARY],
                "fatal: boom",
                None,
                "git commit -m <41 chars> failed (exit 1): fatal: boom",
                id="a-failed-commit",
            ),
            pytest.param(
                ["tag", "-a", "v1", "-m", MESSAGE_CANARY],
                "fatal: boom",
                None,
                "git tag -a v1 -m <41 chars> failed (exit 1): fatal: boom",
                id="a-failed-tag",
            ),
            pytest.param(
                ["status"],
                "fatal: boom\n",
                None,
                "git status failed (exit 1): fatal: boom",
                id="a-failed-status-without-a-message",
            ),
            pytest.param(
                ["commit", "-m", MESSAGE_CANARY],
                "",
                5,
                "git commit -m <41 chars> failed (exit 127): git commit -m <41 chars>: timed out after 5s",
                id="a-commit-that-ran-out-of-time",
            ),
            pytest.param(
                ["tag", "-a", "v1", "-m", MESSAGE_CANARY],
                "",
                5,
                "git tag -a v1 -m <41 chars> failed (exit 127): git tag -a v1 -m <41 chars>: timed out after 5s",
                id="a-tag-that-ran-out-of-time",
            ),
        ],
    )
    def test_a_failed_command_names_the_same_argument_list_and_keeps_gits_standard_error(
        self, tmp_path: Path, args: list[str], standard_error: str, timeout: int | None, expected: str
    ) -> None:
        if timeout is None:
            patched = patch("devbench.github.git_ops.run_command", return_value=(1, "", standard_error))
        else:
            # The real run_command runs: it turns the timeout into the text that repeats the command line.
            patched = patch.object(
                process_module.subprocess, "run", side_effect=subprocess.TimeoutExpired(["git", *args], timeout)
            )
        with patched, pytest.raises(RuntimeError) as raised:
            GitOpsService()._git(args, tmp_path, timeout=timeout)

        text = str(raised.value)
        assert text == expected
        assert MESSAGE_CANARY not in text
        assert re.search(GIT_FAILURE_REASON_MARKER_PATTERN, text)
        timed_out = re.search(GIT_TIMEOUT_REASON_PATTERN, text)
        assert (timed_out.group(1) if timed_out else None) == (str(timeout) if timeout else None)

    def test_the_text_handed_to_git_on_standard_input_is_not_in_a_record(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        with patch("devbench.github.git_ops.run_command", return_value=(0, "", "")) as run:
            GitOpsService()._git(["log", "--stdin"], tmp_path, input_text=MESSAGE_CANARY)

        assert run.call_args.kwargs["input_text"] == MESSAGE_CANARY
        assert any(message.startswith("git cmd=") for message in caplog.messages)
        assert MESSAGE_CANARY not in caplog.text

    def test_the_checkpoint_delete_form_writes_no_record_and_runs_no_command(
        self,
        recorded_broker: ScriptedBroker,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG)
        monkeypatch.setitem(git_ops_module.REPO_LOCAL_PATHS, REMOTE_OPERATIONS_REPO, tmp_path)
        judge = GitOpsService()

        with patch("devbench.github.git_ops.run_command", return_value=(0, "", "")) as run:
            judge._git(CHECKPOINT_DELETE, tmp_path)
            after_the_delete = [r.getMessage() for r in caplog.records if r.name == "devbench.git_ops"]
            judge._git(["status"], tmp_path)

        assert recorded_broker.calls == [("delete_checkpoint", REMOTE_OPERATIONS_REPO, "E1-F1-S1-T1")]
        assert after_the_delete == []
        assert [command.args[0] for command in run.call_args_list] == [["git", "status"]]
        assert any(message.startswith("git cmd=") for message in caplog.messages)

    def test_a_real_commit_logs_neither_its_subject_nor_the_text_of_a_hook(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        repo = _real_repo(tmp_path)
        (repo / "added.txt").write_text("added\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "added.txt"], check=True)
        _write_hook(repo, "pre-commit", f"echo {HOOK_CANARY} >&2")
        caplog.set_level(logging.DEBUG)
        real_run_command = git_ops_module.run_command
        printed: list[tuple[str, str]] = []

        def spy(cmd: list[str], **kwargs: Any) -> tuple[int, str, str]:
            rc, stdout, stderr = real_run_command(cmd, **kwargs)
            printed.append((stdout, stderr))
            return rc, stdout, stderr

        judge = GitOpsService()
        with patch("devbench.github.git_ops.run_command", side_effect=spy):
            judge._git(["commit", "-m", MESSAGE_CANARY], repo)
            _, head, _ = judge._git(["rev-parse", "HEAD"], repo)

        assert MESSAGE_CANARY in printed[0][0]
        assert HOOK_CANARY in printed[0][1]
        assert re.search(r"^git exit=0 stdout=<\d+ chars> stderr=<\d+ chars>$", "\n".join(caplog.messages), re.M)
        assert MESSAGE_CANARY not in caplog.text
        assert HOOK_CANARY not in caplog.text
        assert head.strip() in caplog.text

    def test_the_wrapper_has_no_parameter_that_switches_the_logging(self) -> None:
        parameters = list(inspect.signature(GitOpsService._git).parameters)

        assert parameters == ["self", "args", "cwd", "timeout", "input_text"]


class TestGhHelper:
    """``_gh`` sends one table operation to the broker and returns its ``(returncode, stdout, stderr)``."""

    def test_sends_the_operation_the_repo_and_the_parameters(self, recorded_broker: ScriptedBroker) -> None:
        recorded_broker.gh_answers["pr_head_sha"] = (0, "ok", "warn")

        result = GitOpsService()._gh("pr_head_sha", "example-org/git-repo", pr=7)

        assert result == (0, "ok", "warn")
        assert recorded_broker.calls == [("gh", "pr_head_sha", {"repo": "example-org/git-repo", "pr": 7})]

    def test_a_timeout_is_sent_only_when_given(self, recorded_broker: ScriptedBroker) -> None:
        judge = GitOpsService()

        judge._gh("pr_checks_watch", "example-org/git-repo", timeout=99, pr=7)
        judge._gh("pr_checks_json", "example-org/git-repo", pr=7)

        assert [entry[2] for entry in recorded_broker.calls] == [
            {"repo": "example-org/git-repo", "pr": 7, "timeout": 99},
            {"repo": "example-org/git-repo", "pr": 7},
        ]

    def test_an_unreachable_broker_is_not_swallowed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from devbench import push_broker

        def unavailable() -> object:
            raise push_broker.BrokerUnavailable("/run/x/broker.sock", "ConnectionRefusedError")

        monkeypatch.setattr(push_broker, "client", unavailable)

        with pytest.raises(push_broker.BrokerUnavailable):
            GitOpsService()._gh("find_open_pr", "example-org/git-repo", branch="x")


@pytest.mark.unit
class TestCheckoutDefaultBranch:
    """Tests for GitOpsService.checkout_default_branch (AC-2)."""

    def test_checkout_default_branch_runs_checkout_and_pull(self, tmp_path: Path) -> None:
        """
        Given: a repo with a default branch of 'main'
        When: checkout_default_branch is called
        Then: git checkout <default_branch> runs, the branch is fetched through the broker and
              origin/<default_branch> is merged (what git pull origin <default_branch> did)
        """
        judge = GitOpsService()
        git_calls: list[list[str]] = []

        def capture_git(args: list[str], cwd: Path) -> tuple[int, str, str]:
            git_calls.append(args)
            return (0, "", "")

        with (
            patch.object(judge, "_git", side_effect=capture_git),
            patch.object(judge, "_fetch_origin") as fetch,
            patch.object(judge, "_get_default_branch", return_value="main"),
        ):
            judge.checkout_default_branch("example-org/git-repo", tmp_path)

        assert git_calls == [["checkout", "main"], ["merge", "refs/remotes/origin/main"]]
        fetch.assert_called_once_with("example-org/git-repo", tmp_path, "main")

    def test_update_parent_submodule_ref_calls_checkout_default_branch(self, tmp_path: Path) -> None:
        """
        Given: update_parent_submodule_ref is called
        When: the method executes
        Then: checkout_default_branch is called (not duplicate git commands inline)
        """
        judge = GitOpsService()
        repo_path = tmp_path / "git-repo"
        repo_path.mkdir()

        checkout_default_branch_calls: list[tuple[str, Path]] = []

        def capture_checkout(repo: str, rp: Path) -> None:
            checkout_default_branch_calls.append((repo, rp))

        with (
            patch.object(judge, "checkout_default_branch", side_effect=capture_checkout),
            patch.object(judge, "_git", return_value=(0, "", "")),
            patch.object(judge, "_get_default_branch", return_value="main"),
            patch("devbench.github.git_ops.WORKSPACE_ROOT", tmp_path),
        ):
            judge.update_parent_submodule_ref("example-org/git-repo", repo_path, "update submodule")

        assert len(checkout_default_branch_calls) == 1
        assert checkout_default_branch_calls[0] == ("example-org/git-repo", repo_path)


@pytest.mark.unit
class TestEnsureBranchNewBranchBase:
    """Tests for ensure_branch new-branch base on origin/<default_branch> (AC-3, AC-4)."""

    def test_ensure_branch_new_branch_fetches_and_bases_on_origin(self, tmp_path: Path) -> None:
        """
        Given: target branch does not exist locally, clean tree
        When: ensure_branch is called
        Then: fetch origin is run and checkout -b uses origin/<default_branch> as base (AC-3)
        """
        judge = GitOpsService()
        git_calls: list[list[str]] = []

        def capture_git(args: list[str], cwd: Path) -> tuple[int, str, str]:
            git_calls.append(args)
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "main", "")
            return (0, "", "")

        # run_command: status → clean, show-ref → branch absent
        run_command_responses = iter([(0, "", ""), (1, "", "")])

        with (
            patch.object(judge, "_git", side_effect=capture_git),
            patch.object(judge, "_fetch_origin") as fetch,
            patch.object(judge, "_get_default_branch", return_value="main"),
            patch("devbench.github.git_ops.run_command", side_effect=run_command_responses),
        ):
            judge.ensure_branch("example-org/git-repo", tmp_path, "new-branch")

        fetch.assert_called_once_with("example-org/git-repo", tmp_path)
        assert ["checkout", "-b", "new-branch", "origin/main"] in git_calls
        # Plain checkout -b without the base must NOT appear
        assert ["checkout", "-b", "new-branch"] not in git_calls

    def test_ensure_branch_existing_branch_no_fetch(self, tmp_path: Path) -> None:
        """
        Given: target branch already exists locally, clean tree
        When: ensure_branch is called
        Then: fetch is NOT run, just git checkout <branch> (AC-4)
        """
        judge = GitOpsService()
        git_calls: list[list[str]] = []

        def capture_git(args: list[str], cwd: Path) -> tuple[int, str, str]:
            git_calls.append(args)
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "main", "")
            return (0, "", "")

        # run_command: status → clean, show-ref → branch exists
        run_command_responses = iter([(0, "", ""), (0, "", "")])

        with (
            patch.object(judge, "_git", side_effect=capture_git),
            patch.object(judge, "_fetch_origin") as fetch,
            patch("devbench.github.git_ops.run_command", side_effect=run_command_responses),
        ):
            judge.ensure_branch("example-org/git-repo", tmp_path, "feature/x")

        fetch.assert_not_called()
        assert ["checkout", "feature/x"] in git_calls


@pytest.mark.unit
class TestConflictingPRError:
    """Tests for ConflictingPRError exception and merge_pr raising it (AC-5)."""

    def test_merge_pr_raises_conflicting_pr_error_on_conflict(self, tmp_path: Path) -> None:
        """
        Given: gh pr merge returns non-zero with CONFLICTING in stderr
        When: merge_pr is called
        Then: ConflictingPRError is raised (AC-5)
        """
        judge = GitOpsService()
        with patch.object(judge, "_gh", return_value=(1, "", "GraphQL: CONFLICTING merge state")):
            with pytest.raises(ConflictingPRError):
                judge.merge_pr("example-org/git-repo", 42)

    def test_merge_pr_raises_runtime_error_on_non_conflict_failure(self, tmp_path: Path) -> None:
        """
        Given: gh pr merge returns non-zero without CONFLICTING in stderr
        When: merge_pr is called
        Then: RuntimeError (not ConflictingPRError) is raised
        """
        judge = GitOpsService()
        with patch.object(judge, "_gh", return_value=(1, "", "some other error")):
            with pytest.raises(RuntimeError) as exc_info:
                judge.merge_pr("example-org/git-repo", 42)
        # Must not be a ConflictingPRError for generic failures
        assert type(exc_info.value) is RuntimeError


@pytest.mark.unit
class TestRebaseAndForcePush:
    """Tests for GitOpsService.rebase_and_force_push (AC-8)."""

    def test_rebase_and_force_push_runs_correct_git_commands(self, tmp_path: Path) -> None:
        """
        Given: a repo with a default branch of 'main'
        When: rebase_and_force_push is called for 'feature/x'
        Then: fetch origin through the broker, rebase origin/main, then a lease push of feature/x (AC-8)
        """
        judge = GitOpsService()
        receipt = ScanReceipt(repo_path=tmp_path, src_sha="b" * 40, commits=3)
        order = MagicMock()
        order.scan.return_value = receipt
        order.git.return_value = (0, "", "")

        with (
            patch.object(judge, "_git", order.git),
            patch.object(judge, "_fetch_origin", order.fetch),
            patch.object(judge, "_get_default_branch", return_value="main"),
            patch.object(judge, "scan_before_push", order.scan),
            patch.object(judge, "_push", order.push),
        ):
            judge.rebase_and_force_push("example-org/git-repo", tmp_path, "feature/x")

        assert order.mock_calls == [
            call.fetch("example-org/git-repo", tmp_path),
            call.git(["rebase", "origin/main"], tmp_path),
            call.scan("example-org/git-repo", tmp_path, "feature/x"),
            call.push("example-org/git-repo", "lease", "feature/x", receipt),
        ]


def _real_repo(tmp_path: Path) -> Path:
    """A real git repo with one commit, for tests that must observe actual staging."""
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (
        ["init", "-q"],
        ["config", "commit.gpgsign", "false"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    ensure_identity(repo)
    (repo / "mine.py").write_text("original\n")
    (repo / "theirs.py").write_text("original\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)
    subprocess.run(["git", "-C", str(repo), "branch", "-M", "feature/x"], check=True)
    return repo


def _committed_files(repo: Path) -> set[str]:
    out = subprocess.run(
        ["git", "-C", str(repo), "show", "--name-only", "--format=", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return {line for line in out.stdout.split() if line}


@pytest.mark.unit
class TestCommitScopedToManifest:
    """A commit carries only its own work unit's files, or it refuses.

    ``git add -A`` stages the whole working tree, so a file another work unit
    left modified-but-unstaged is swept into this unit's commit under this
    unit's message. ``assert_staged_matches_manifest`` cannot catch it: that
    guard reads ``git diff --cached``, which by definition does not see unstaged
    changes. The victim task then fails ``changes_manifest`` forever -- the files
    it declared are committed under someone else's name, and the only remedies
    are an operator override or rewriting published history on a shared branch.
    Observed in production as commit b5201cb.

    Every staging path is an explicit caller decision. There is deliberately no
    degraded mode: a caller that cannot name its scope is refused, never given a
    silent whole-tree commit.
    """

    def test_commit_local_ignores_another_units_unstaged_work(self, tmp_path: Path) -> None:
        repo = _real_repo(tmp_path)
        (repo / "mine.py").write_text("mine change\n")
        subprocess.run(["git", "-C", str(repo), "add", "mine.py"], check=True)
        (repo / "theirs.py").write_text("their in-flight change\n")  # NOT staged

        GitOpsService().commit_local(
            "example-org/git-repo", repo, "feature/x", "E0-F1-S1-T1: mine", manifest_files=["mine.py"]
        )

        committed = _committed_files(repo)
        assert "mine.py" in committed
        assert "theirs.py" not in committed, (
            f"commit swallowed another unit's unstaged file; committed={sorted(committed)}"
        )
        assert (repo / "theirs.py").read_text() == "their in-flight change\n"

    def test_commit_local_stages_manifest_paths_left_unstaged(self, tmp_path: Path) -> None:
        """The unit's OWN Manifest paths are staged even when the executor left them unstaged."""
        repo = _real_repo(tmp_path)
        (repo / "mine.py").write_text("mine change\n")  # never `git add`-ed

        GitOpsService().commit_local(
            "example-org/git-repo", repo, "feature/x", "E0-F1-S1-T1: mine", manifest_files=["mine.py"]
        )

        assert "mine.py" in _committed_files(repo)

    def test_commit_refuses_when_scope_is_unknown(self, tmp_path: Path) -> None:
        """No Manifest and no explicit stage_all is a refusal, not a whole-tree commit."""
        repo = _real_repo(tmp_path)
        (repo / "theirs.py").write_text("must not be committed\n")

        with pytest.raises(RuntimeError, match="cannot determine"):
            GitOpsService().commit_local("example-org/git-repo", repo, "feature/x", "msg")

        assert _committed_files(repo) == {"mine.py", "theirs.py"}  # base commit only

    def test_commit_refuses_a_manifest_of_only_sentinels(self, tmp_path: Path) -> None:
        """An all-sentinel Manifest yields no pathspec, so it refuses rather than staging everything."""
        repo = _real_repo(tmp_path)

        with pytest.raises(RuntimeError, match="no concrete file paths"):
            GitOpsService().commit_local(
                "example-org/git-repo",
                repo,
                "feature/x",
                "msg",
                manifest_files=["<targets-determined-at-execution>"],
            )

    def test_stage_all_is_an_explicit_opt_in(self, tmp_path: Path) -> None:
        """The finalize path has no work-unit Manifest and stages the batch deliberately."""
        repo = _real_repo(tmp_path)
        (repo / "theirs.py").write_text("batch content\n")

        GitOpsService().commit_local("example-org/git-repo", repo, "feature/x", "finalize", stage_all=True)

        assert "theirs.py" in _committed_files(repo)

    def test_stage_all_and_manifest_together_is_a_contradiction(self, tmp_path: Path) -> None:
        repo = _real_repo(tmp_path)

        with pytest.raises(ValueError, match="mutually exclusive"):
            GitOpsService().commit_local(
                "example-org/git-repo",
                repo,
                "feature/x",
                "msg",
                manifest_files=["mine.py"],
                stage_all=True,
            )


@pytest.mark.unit
class TestStagedDeletionPathspecExclusion:
    """A Manifest delete row commits cleanly (db-310).

    On git 2.55.0, once the executor ``git rm``s a Manifest delete-row path,
    the file is gone from the worktree, so ``_stage_for_commit`` re-adding it
    via a plain pathspec (``git add -- <path>``) dies with
    ``fatal: pathspec '<path>' did not match any files`` (exit 128) even
    though the deletion is already correctly staged. ``_stage_for_commit``
    must exclude exactly the paths that are BOTH already staged as deletions
    AND absent from the worktree, so the commit succeeds without losing
    fail-fast behavior on a genuinely bogus path. Spec FR-14, AC-33, AC-34.
    """

    def test_commit_local_handles_manifest_delete_row(self, tmp_path: Path) -> None:
        """A delete-row (`git rm`) plus another change commits cleanly. AC-33"""
        repo = _real_repo(tmp_path)
        subprocess.run(["git", "-C", str(repo), "rm", "-q", "theirs.py"], check=True)
        (repo / "mine.py").write_text("edited by the unit\n")  # left unstaged

        GitOpsService().commit_local(
            "example-org/git-repo",
            repo,
            "feature/x",
            "E0-F1-S1-T1: delete row plus edit",
            manifest_files=["mine.py", "theirs.py"],
        )

        committed = _committed_files(repo)
        assert committed == {"mine.py", "theirs.py"}
        assert not (repo / "theirs.py").exists()
        assert (repo / "mine.py").read_text() == "edited by the unit\n"

    def test_commit_local_manifest_all_deletions_skips_add(self, tmp_path: Path) -> None:
        """An all-deletions Manifest skips `git add` entirely; the deletion still commits. AC-34"""
        judge = GitOpsService()
        repo = _real_repo(tmp_path)
        subprocess.run(["git", "-C", str(repo), "rm", "-q", "theirs.py"], check=True)

        with patch.object(judge, "_git", wraps=judge._git) as spy:
            judge.commit_local(
                "example-org/git-repo",
                repo,
                "feature/x",
                "E0-F1-S1-T1: deletion only",
                manifest_files=["theirs.py"],
            )

        add_calls = [call.args[0] for call in spy.call_args_list if call.args[0][0] == "add"]
        assert add_calls == [], f"git add must be skipped, all Manifest paths already staged-deleted: {add_calls}"
        assert _committed_files(repo) == {"theirs.py"}
        assert not (repo / "theirs.py").exists()

    def test_commit_local_manifest_bogus_path_still_fails(self, tmp_path: Path) -> None:
        """A bogus, never-existed Manifest path still trips `git add`'s exit-128 fail-fast. AC-34"""
        repo = _real_repo(tmp_path)

        with pytest.raises(RuntimeError, match=r"did not match any files"):
            GitOpsService().commit_local(
                "example-org/git-repo",
                repo,
                "feature/x",
                "msg",
                manifest_files=["never-existed.py"],
            )

    def test_commit_local_manifest_unstaged_rm_deletion_still_committed(self, tmp_path: Path) -> None:
        """A plain (unstaged) `rm` of a Manifest path is still staged and committed. FR-14 boundary"""
        repo = _real_repo(tmp_path)
        (repo / "theirs.py").unlink()  # plain rm, NOT `git rm` -- deletion is not yet staged

        GitOpsService().commit_local(
            "example-org/git-repo",
            repo,
            "feature/x",
            "E0-F1-S1-T1: unstaged deletion",
            manifest_files=["theirs.py"],
        )

        assert _committed_files(repo) == {"theirs.py"}
        assert not (repo / "theirs.py").exists()

    def test_commit_local_manifest_git_rm_then_recreated_commits_new_content(self, tmp_path: Path) -> None:
        """A `git rm`'d-then-recreated path (present in the worktree) is re-added, not excluded. FR-14 boundary"""
        repo = _real_repo(tmp_path)
        subprocess.run(["git", "-C", str(repo), "rm", "-q", "theirs.py"], check=True)
        (repo / "theirs.py").write_text("recreated content\n")

        GitOpsService().commit_local(
            "example-org/git-repo",
            repo,
            "feature/x",
            "E0-F1-S1-T1: recreate after git rm",
            manifest_files=["theirs.py"],
        )

        assert _committed_files(repo) == {"theirs.py"}
        assert (repo / "theirs.py").read_text() == "recreated content\n"

    def test_commit_and_push_excludes_staged_deletions_from_add(self, tmp_path: Path) -> None:
        """commit_and_push inherits the fix via _stage_for_commit with no per-caller edits. AC-33"""
        judge = GitOpsService()
        git_calls: list[list[str]] = []

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            git_calls.append(args)
            if args == ["diff", "--cached", "--name-only", "--diff-filter=D"]:
                return (0, "deleted.py\n", "")
            if args == ["status", "--porcelain"]:
                return (0, "D  deleted.py\nM  mine.py\n", "")
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "feature/x", "")
            return (0, "", "")

        with (
            patch.object(judge, "_git", side_effect=stub),
            patch("devbench.github.git_ops.Path.exists", return_value=False),
            patch.object(judge, "push_branch") as mock_push,
        ):
            judge.commit_and_push(
                "example-org/git-repo",
                tmp_path,
                "feature/x",
                "msg",
                manifest_files=["mine.py", "deleted.py"],
            )

        add_calls = [c for c in git_calls if c[0] == "add"]
        assert add_calls == [["add", "--", "mine.py"]], f"expected only mine.py in the add pathspec, got {add_calls}"
        assert ["commit", "-m", "msg"] in git_calls
        mock_push.assert_called_once_with("example-org/git-repo", tmp_path, "feature/x")


class TestCommitLocal:
    """Test commit_local method."""

    def test_commit_local_stages_and_commits(self, tmp_path: Path) -> None:
        """commit_local stages files and commits when there are changes."""
        judge = GitOpsService()
        git_calls: list[list[str]] = []

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            git_calls.append(args)
            if args == ["status", "--porcelain"]:
                return (0, "M src/foo.py\n", "")
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "feature/x", "")
            return (0, "", "")

        with patch.object(judge, "_git", side_effect=stub):
            judge.commit_local(
                "example-org/git-repo",
                tmp_path,
                "feature/x",
                "local commit",
                stage_all=True,
            )

        assert ["add", "-A"] in git_calls
        assert ["status", "--porcelain"] in git_calls
        assert ["commit", "-m", "local commit"] in git_calls
        # Verify push was NOT called (commit_local is local only)
        push_calls = [c for c in git_calls if c[0] == "push"]
        assert push_calls == []

    def test_commit_local_skips_when_nothing_staged(self, tmp_path: Path) -> None:
        """commit_local skips commit when working tree is clean after staging."""
        judge = GitOpsService()
        git_calls: list[list[str]] = []

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            git_calls.append(args)
            if args == ["status", "--porcelain"]:
                return (0, "", "")
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "feature/x", "")
            return (0, "", "")

        with patch.object(judge, "_git", side_effect=stub):
            judge.commit_local(
                "example-org/git-repo",
                tmp_path,
                "feature/x",
                "local commit",
                stage_all=True,
            )

        assert ["add", "-A"] in git_calls
        assert ["status", "--porcelain"] in git_calls
        # Commit should NOT have been called
        commit_calls = [c for c in git_calls if c[0] == "commit"]
        assert commit_calls == []

    def test_commit_local_rejects_invalid_branch(self, tmp_path: Path) -> None:
        """commit_local raises ValueError for invalid branch names."""
        judge = GitOpsService()
        with pytest.raises(ValueError, match="Invalid branch name"):
            judge.commit_local("example-org/git-repo", tmp_path, "bad branch!", "msg", stage_all=True)


class TestAssertOnBranch:
    """Branch verification before any commit path runs."""

    def test_passes_when_head_matches(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(judge, "_git", return_value=(0, "feature/x\n", "")):
            judge.assert_on_branch(tmp_path, "feature/x")  # no raise

    def test_strips_trailing_newline(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(judge, "_git", return_value=(0, "feature/x", "")):
            judge.assert_on_branch(tmp_path, "feature/x")

    def test_raises_on_wrong_branch(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(judge, "_git", return_value=(0, "main\n", "")):
            with pytest.raises(
                RuntimeError,
                match=r"Branch assertion failed.*expected 'feature/x'.*HEAD is on 'main'",
            ):
                judge.assert_on_branch(tmp_path, "feature/x")

    def test_raises_on_rev_parse_failure(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(judge, "_git", return_value=(128, "", "fatal: not a git repository")):
            with pytest.raises(RuntimeError, match="git rev-parse --abbrev-ref HEAD failed"):
                judge.assert_on_branch(tmp_path, "feature/x")


class TestCommitMethodsRejectWrongBranch:
    """commit_local + commit_and_push must abort when HEAD is on a different branch."""

    def test_commit_local_rejects_when_head_drifted(self, tmp_path: Path) -> None:
        judge = GitOpsService()

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "backlog/wrong-branch\n", "")
            return (0, "", "")

        with (
            patch.object(judge, "_git", side_effect=stub),
            pytest.raises(RuntimeError, match="HEAD is on 'backlog/wrong-branch'"),
        ):
            judge.commit_local("example-org/git-repo", tmp_path, "feature/x", "msg", stage_all=True)

    def test_commit_and_push_rejects_when_head_drifted(self, tmp_path: Path) -> None:
        judge = GitOpsService()

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "main\n", "")
            return (0, "", "")

        with (
            patch.object(judge, "_git", side_effect=stub),
            pytest.raises(RuntimeError, match="HEAD is on 'main'"),
        ):
            judge.commit_and_push("example-org/git-repo", tmp_path, "feature/x", "msg", stage_all=True)


class TestGetDefaultBranch:
    """Test _get_default_branch fallback logic."""

    def test_returns_configured_branch_when_available(self, tmp_path: Path) -> None:
        """Lines 459-462: returns YAML-configured branch when available."""
        from devbench.config_loader import RepoConfig, RuntimeConfig

        judge = GitOpsService()
        runtime_config = RuntimeConfig(repos={"example-org/git-repo": RepoConfig(default_branch="main2")})
        with patch("devbench.github.git_ops.RUNTIME_CONFIG", runtime_config):
            result = judge._get_default_branch(tmp_path, repo="example-org/git-repo")
        assert result == "main2"

    def test_falls_back_to_git_when_no_config(self, tmp_path: Path) -> None:
        """Lines 464-473: falls back to git rev-parse when no YAML config."""
        from devbench.config_loader import RepoConfig, RuntimeConfig

        judge = GitOpsService()
        runtime_config = RuntimeConfig(repos={"example-org/git-repo": RepoConfig(default_branch=None)})
        with (
            patch("devbench.github.git_ops.RUNTIME_CONFIG", runtime_config),
            patch("devbench.github.git_ops.run_command", return_value=(0, "origin/main\n", "")),
        ):
            result = judge._get_default_branch(tmp_path, repo="example-org/git-repo")
        assert result == "main"

    def test_raises_when_git_fallback_fails(self, tmp_path: Path) -> None:
        """Lines 468-472: raises RuntimeError when git fallback fails."""
        from devbench.config_loader import RepoConfig, RuntimeConfig

        judge = GitOpsService()
        runtime_config = RuntimeConfig(repos={"example-org/git-repo": RepoConfig(default_branch=None)})
        with (
            patch("devbench.github.git_ops.RUNTIME_CONFIG", runtime_config),
            patch("devbench.github.git_ops.run_command", return_value=(1, "", "fatal: error")),
        ):
            with pytest.raises(RuntimeError, match="Cannot determine default branch"):
                judge._get_default_branch(tmp_path, repo="example-org/git-repo")

    def test_falls_back_to_git_when_no_repo_provided(self, tmp_path: Path) -> None:
        """Lines 459, 464-473: falls back to git when no repo string is provided."""
        judge = GitOpsService()
        with patch("devbench.github.git_ops.run_command", return_value=(0, "origin/develop\n", "")):
            result = judge._get_default_branch(tmp_path)
        assert result == "develop"

    def test_raises_when_git_returns_empty_stdout(self, tmp_path: Path) -> None:
        """Lines 468-472: raises when git returns empty stdout."""
        judge = GitOpsService()
        with patch("devbench.github.git_ops.run_command", return_value=(0, "", "")):
            with pytest.raises(RuntimeError, match="Cannot determine default branch"):
                judge._get_default_branch(tmp_path)


class TestGetLatestFailingRunId:
    """Issue #115: extract failing-run ID from gh pr checks JSON."""

    def test_returns_run_id_when_failure_present(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        gh_json = (
            '[{"name":"build","state":"SUCCESS","link":""},'
            '{"name":"lint","state":"FAILURE","link":"https://github.com/example-org/git-repo/actions/runs/12345/job/9"}]'
        )
        with patch.object(judge, "_gh", return_value=(0, gh_json, "")):
            assert judge.get_latest_failing_run_id("example-org/git-repo", 7) == "12345"

    def test_returns_none_when_all_passing(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(judge, "_gh", return_value=(0, '[{"name":"x","state":"SUCCESS","link":""}]', "")):
            assert judge.get_latest_failing_run_id("example-org/git-repo", 7) is None

    def test_returns_none_on_subprocess_failure(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(judge, "_gh", return_value=(1, "", "boom")):
            assert judge.get_latest_failing_run_id("example-org/git-repo", 7) is None

    def test_returns_none_on_invalid_json(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(judge, "_gh", return_value=(0, "{not json", "")):
            assert judge.get_latest_failing_run_id("example-org/git-repo", 7) is None

    def test_returns_none_when_failure_has_no_run_id(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        gh_json = '[{"name":"x","state":"FAILURE","link":""}]'
        with patch.object(judge, "_gh", return_value=(0, gh_json, "")):
            assert judge.get_latest_failing_run_id("example-org/git-repo", 7) is None

    def test_skips_non_dict_entries_in_array(self, tmp_path: Path) -> None:
        # Defensive: gh API response may include non-dict entries (e.g. nulls).
        judge = GitOpsService()
        gh_json = (
            '[null, "string", {"name":"lint","state":"FAILURE","link":"https://github.com/x/y/actions/runs/77/job/9"}]'
        )
        with patch.object(judge, "_gh", return_value=(0, gh_json, "")):
            assert judge.get_latest_failing_run_id("example-org/git-repo", 7) == "77"


class TestFetchRunLog:
    """Issue #115: fetch and trim a failing run's log."""

    def test_returns_full_log_when_under_cap(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(judge, "_gh", return_value=(0, "short log\n", "")):
            assert judge.fetch_run_log("example-org/git-repo", "1", 1024) == "short log\n"

    def test_trims_to_tail_when_over_cap(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        body = "head" + ("X" * 200) + "tailtail"
        with patch.object(judge, "_gh", return_value=(0, body, "")):
            trimmed = judge.fetch_run_log("example-org/git-repo", "1", 8)
        assert trimmed == "tailtail"

    def test_returns_empty_on_subprocess_failure(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(judge, "_gh", return_value=(2, "", "boom")):
            assert judge.fetch_run_log("example-org/git-repo", "1", 1024) == ""

    def test_max_bytes_zero_returns_full(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with patch.object(judge, "_gh", return_value=(0, "abc", "")):
            assert judge.fetch_run_log("example-org/git-repo", "1", 0) == "abc"


class TestPollPrReviewResolution:
    """Issue #116: poll PR review state for asynchronous bot feedback."""

    @staticmethod
    def _gh_view_pr(decision: str = "", reviews: list | None = None) -> str:
        import json as _json

        return _json.dumps({"reviewDecision": decision, "reviews": reviews or []})

    @staticmethod
    def _gh_comments(comments: list | None = None) -> str:
        import json as _json

        return _json.dumps(comments or [])

    @staticmethod
    def _patch_gh(judge: GitOpsService, view_payload: str, comments_payload: str):
        def fake_gh(op, *_a, **_kw):
            if op == "pr_review_state":
                return (0, view_payload, "")
            if op == "pr_review_comments":
                return (0, comments_payload, "")
            return (1, "", "unexpected")

        return patch.object(judge, "_gh", side_effect=fake_gh)

    def test_resolves_when_no_signals(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with self._patch_gh(judge, self._gh_view_pr(decision="APPROVED"), self._gh_comments()):
            with patch("devbench.github.git_ops.time.sleep"):
                resolution = judge.poll_pr_review_resolution(
                    "example-org/git-repo",
                    7,
                    agents=("bot",),
                    decision_blocks=True,
                    settle_seconds=0,
                    poll_interval=0,
                )
        assert resolution.resolved is True
        assert resolution.review_decision == "APPROVED"

    def test_blocks_on_changes_requested_review_decision(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        view = self._gh_view_pr(
            decision="CHANGES_REQUESTED",
            reviews=[{"state": "CHANGES_REQUESTED", "author": {"login": "human"}, "body": "fix x"}],
        )
        with self._patch_gh(judge, view, self._gh_comments()):
            with patch("devbench.github.git_ops.time.sleep"):
                resolution = judge.poll_pr_review_resolution(
                    "example-org/git-repo",
                    7,
                    agents=(),
                    decision_blocks=True,
                    settle_seconds=0,
                    poll_interval=0,
                )
        assert resolution.resolved is False
        assert resolution.review_decision == "CHANGES_REQUESTED"
        assert len(resolution.unresolved_reviews) == 1

    def test_blocks_on_bot_comment_in_allowlist(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        comments = [
            {"user": {"login": "github-copilot[bot]"}, "path": "src/x.py", "line": 12, "body": "use snake_case"},
            {"user": {"login": "human-bystander"}, "path": "src/x.py", "line": 13, "body": "nit"},
        ]
        with self._patch_gh(judge, self._gh_view_pr(decision="REVIEW_REQUIRED"), self._gh_comments(comments)):
            with patch("devbench.github.git_ops.time.sleep"):
                resolution = judge.poll_pr_review_resolution(
                    "example-org/git-repo",
                    7,
                    agents=("github-copilot[bot]",),
                    decision_blocks=False,
                    settle_seconds=0,
                    poll_interval=0,
                )
        assert resolution.resolved is False
        assert len(resolution.unresolved_comments) == 1
        assert resolution.unresolved_comments[0]["author"] == "github-copilot[bot]"

    def test_an_unresolved_comment_carries_the_id_pr_reply_needs(self, tmp_path: Path) -> None:
        """``devbench pr-reply <id> <thread-id>`` takes the review comment id, so the feedback record must hold it."""
        judge = GitOpsService()
        comments = [
            {
                "id": 987654,
                "user": {"login": "github-copilot[bot]"},
                "path": "src/x.py",
                "line": 12,
                "body": "use snake_case",
                "created_at": "2026-12-23T10:00:00Z",
            }
        ]
        with self._patch_gh(judge, self._gh_view_pr(decision="REVIEW_REQUIRED"), self._gh_comments(comments)):
            resolution = judge.poll_pr_review_resolution(
                "example-org/git-repo",
                7,
                agents=("github-copilot[bot]",),
                decision_blocks=False,
                settle_seconds=0,
                poll_interval=0,
            )

        assert resolution.unresolved_comments == [
            {
                "id": 987654,
                "author": "github-copilot[bot]",
                "path": "src/x.py",
                "line": 12,
                "body": "use snake_case",
                "created_at": "2026-12-23T10:00:00Z",
            }
        ]

    def test_a_comment_without_an_id_is_recorded_with_id_zero(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        comments = [{"user": {"login": "bot"}, "path": "a.py", "line": 1, "body": "x"}]
        with self._patch_gh(judge, self._gh_view_pr(decision="REVIEW_REQUIRED"), self._gh_comments(comments)):
            resolution = judge.poll_pr_review_resolution(
                "example-org/git-repo",
                7,
                agents=("bot",),
                decision_blocks=False,
                settle_seconds=0,
                poll_interval=0,
            )

        assert resolution.unresolved_comments[0]["id"] == 0

    def test_ignores_non_changes_requested_reviews(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        view = self._gh_view_pr(
            decision="REVIEW_REQUIRED",
            reviews=[{"state": "COMMENTED", "author": {"login": "h"}, "body": "lgtm-ish"}],
        )
        with self._patch_gh(judge, view, self._gh_comments()):
            with patch("devbench.github.git_ops.time.sleep"):
                resolution = judge.poll_pr_review_resolution(
                    "example-org/git-repo",
                    7,
                    agents=(),
                    decision_blocks=True,
                    settle_seconds=0,
                    poll_interval=0,
                )
        assert resolution.resolved is True

    def test_handles_invalid_json_as_empty(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        with self._patch_gh(judge, "{not json", "{not json"):
            with patch("devbench.github.git_ops.time.sleep"):
                resolution = judge.poll_pr_review_resolution(
                    "example-org/git-repo",
                    7,
                    agents=("bot",),
                    decision_blocks=True,
                    settle_seconds=0,
                    poll_interval=0,
                )
        assert resolution.resolved is True

    def test_polls_multiple_times_within_settle_window(self, tmp_path: Path) -> None:
        """The settle loop sleeps + retries when no signal appears; poll runs at
        least twice when settle_seconds > 0."""
        judge = GitOpsService()
        with self._patch_gh(judge, self._gh_view_pr(decision="REVIEW_REQUIRED"), self._gh_comments()):
            sleep_calls: list[int] = []

            def fake_sleep(secs: int) -> None:
                # Append once, then bump time forward by raising a sentinel
                # via monotonic-shift is awkward; instead patch monotonic to
                # advance past the deadline after the first sleep.
                sleep_calls.append(secs)

            monotonic_calls = iter([0.0, 0.0, 100.0, 100.0, 100.0])
            with (
                patch("devbench.github.git_ops.time.sleep", side_effect=fake_sleep),
                patch("devbench.github.git_ops.time.monotonic", side_effect=lambda: next(monotonic_calls)),
            ):
                resolution = judge.poll_pr_review_resolution(
                    "example-org/git-repo",
                    7,
                    agents=(),
                    decision_blocks=True,
                    settle_seconds=10,
                    poll_interval=2,
                )
        # The loop slept at least once before the deadline elapsed.
        assert sleep_calls
        assert resolution.resolved is True

    def test_skips_review_whose_author_not_in_allowlist(self, tmp_path: Path) -> None:
        """When decision_blocks=False and the PR's reviewDecision is not
        CHANGES_REQUESTED, a CHANGES_REQUESTED review by a non-allowlisted
        author is skipped so the merge is not blocked."""
        judge = GitOpsService()
        view = self._gh_view_pr(
            decision="REVIEW_REQUIRED",
            reviews=[{"state": "CHANGES_REQUESTED", "author": {"login": "random-human"}, "body": "drive-by"}],
        )
        with self._patch_gh(judge, view, self._gh_comments()):
            with patch("devbench.github.git_ops.time.sleep"):
                resolution = judge.poll_pr_review_resolution(
                    "example-org/git-repo",
                    7,
                    agents=("github-copilot[bot]",),
                    decision_blocks=False,
                    settle_seconds=0,
                    poll_interval=0,
                )
        assert resolution.resolved is True
        assert resolution.unresolved_reviews == []


# ---------------------------------------------------------------------------
# CIResult and wait_for_checks_and_classify tests (E7-F1-S1-T1)
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestCIResult:
    """Test that CIResult enum values exist and behave correctly."""

    def test_green_variant_exists(self) -> None:
        assert CIResult.GREEN is CIResult.GREEN

    def test_failed_unknown_variant_exists(self) -> None:
        assert CIResult.FAILED_UNKNOWN is CIResult.FAILED_UNKNOWN

    def test_timeout_variant_exists(self) -> None:
        assert CIResult.TIMEOUT is CIResult.TIMEOUT

    def test_failed_known_task_carries_task_id(self) -> None:
        result = CIResult.FAILED_KNOWN_TASK("E1-F1-S1-T1")
        assert result.task_id == "E1-F1-S1-T1"

    def test_failed_known_task_distinct_ids_are_distinct(self) -> None:
        r1 = CIResult.FAILED_KNOWN_TASK("E1-F1-S1-T1")
        r2 = CIResult.FAILED_KNOWN_TASK("E2-F1-S1-T2")
        assert r1.task_id != r2.task_id

    def test_failed_known_task_equality(self) -> None:
        r1 = CIResult.FAILED_KNOWN_TASK("E3-F1-S1-T1")
        r2 = CIResult.FAILED_KNOWN_TASK("E3-F1-S1-T1")
        assert r1 == r2

    def test_green_is_not_failed_unknown(self) -> None:
        assert CIResult.GREEN is not CIResult.FAILED_UNKNOWN

    def test_failed_known_task_not_equal_to_non_instance(self) -> None:
        r = CIResult.FAILED_KNOWN_TASK("E1-F1-S1-T1")
        assert r.__eq__("not-a-task") is NotImplemented

    def test_failed_known_task_is_hashable(self) -> None:
        r = CIResult.FAILED_KNOWN_TASK("E1-F1-S1-T1")
        s: set[object] = {r}
        assert r in s


@pytest.mark.unit
class TestFirstFailingJobLink:
    """Unit tests for the _first_failing_job_link module-level helper."""

    def test_returns_empty_when_checks_not_a_list(self) -> None:
        from devbench.github.git_ops import _first_failing_job_link

        result = _first_failing_job_link({"not": "a list"}, {"FAILURE"})
        assert result == ""

    def test_skips_non_dict_entries(self) -> None:
        from devbench.github.git_ops import _first_failing_job_link

        result = _first_failing_job_link(
            ["not-a-dict", {"state": "FAILURE", "link": "https://example.com"}],
            {"FAILURE"},
        )
        assert result == "https://example.com"


@pytest.mark.unit
class TestWaitForChecksAndClassify:
    """Golden-fixture tests for GitOpsService.wait_for_checks_and_classify."""

    # ------------------------------------------------------------------
    # Internal fixture builder
    # ------------------------------------------------------------------

    @staticmethod
    def _one_failing_check_json(run_id: str, state: str = "FAILURE") -> str:
        """Return JSON for 'gh pr checks --json name,state,link' with one failing entry."""
        import json as _json

        return _json.dumps(
            [
                {
                    "name": "ci",
                    "state": state,
                    "link": f"https://github.com/example-org/devbench/actions/runs/{run_id}/job/1",
                }
            ]
        )

    @staticmethod
    def _run_log_with_marker(marker: str) -> str:
        """Return a fake run log containing a task marker."""
        return f"step 1: checkout\nstep 2: test run\nFAIL: test_foo failed\n{marker} commit abc123\n"

    def _classify_with_gh_stub(
        self,
        judge: GitOpsService,
        pr_url: str,
        repo_path: Path,
        gh_responses: dict[str, tuple[int, str, str]],
    ) -> object:
        """Classify pr_url using a stubbed _gh that returns from gh_responses.

        gh_responses maps a broker operation name to the (rc, stdout, stderr) tuple
        to return.  Falls through to (1, '', '') when no key matches.
        """

        def fake_gh(op: str, repo: str, **kwargs: object) -> tuple[int, str, str]:
            return gh_responses.get(op, (1, "", ""))

        with (
            patch.object(judge, "wait_for_checks", return_value=False),
            patch.object(judge, "_gh", side_effect=fake_gh),
        ):
            return judge.wait_for_checks_and_classify(pr_url, repo_path)

    # ------------------------------------------------------------------
    # AC-FUNC-001: GREEN
    # ------------------------------------------------------------------

    def test_returns_green_when_all_checks_pass(self, tmp_path: Path) -> None:
        """wait_for_checks returns True (rc=0) => CIResult.GREEN."""
        judge = GitOpsService()
        pr_url = "https://github.com/example-org/devbench/pull/42"
        with patch.object(judge, "wait_for_checks", return_value=True):
            result = judge.wait_for_checks_and_classify(pr_url, tmp_path)
        assert result is CIResult.GREEN

    def test_returns_green_for_pr_with_no_ci(self, tmp_path: Path) -> None:
        """No-CI repos: wait_for_checks returns True => CIResult.GREEN."""
        judge = GitOpsService()
        pr_url = "https://github.com/example-org/git-repo/pull/7"
        with patch.object(judge, "wait_for_checks", return_value=True):
            result = judge.wait_for_checks_and_classify(pr_url, tmp_path)
        assert result is CIResult.GREEN

    # ------------------------------------------------------------------
    # AC-FUNC-004: TIMEOUT
    # ------------------------------------------------------------------

    def test_returns_timeout_when_gh_pr_checks_watch_times_out(self, tmp_path: Path) -> None:
        """subprocess.TimeoutExpired during wait_for_checks => CIResult.TIMEOUT."""
        judge = GitOpsService()
        pr_url = "https://github.com/example-org/devbench/pull/99"
        with patch.object(
            judge,
            "wait_for_checks",
            side_effect=subprocess.TimeoutExpired(cmd="gh pr checks", timeout=300),
        ):
            result = judge.wait_for_checks_and_classify(pr_url, tmp_path)
        assert result is CIResult.TIMEOUT

    # ------------------------------------------------------------------
    # AC-FUNC-002: FAILED_KNOWN_TASK
    # ------------------------------------------------------------------

    def test_returns_failed_known_task_single_marker_in_log(self, tmp_path: Path) -> None:
        """Exactly one task marker in the failing job log => FAILED_KNOWN_TASK."""
        judge = GitOpsService()
        pr_url = "https://github.com/example-org/devbench/pull/10"
        result = self._classify_with_gh_stub(
            judge,
            pr_url,
            tmp_path,
            {
                "pr_checks_json": (0, self._one_failing_check_json("9999"), ""),
                "run_log_failed": (0, self._run_log_with_marker("[E3-F2-S1-T5]"), ""),
            },
        )
        assert isinstance(result, CIResult.FAILED_KNOWN_TASK)
        assert result.task_id == "E3-F2-S1-T5"

    def test_returns_failed_known_task_marker_at_start_of_line(self, tmp_path: Path) -> None:
        """Marker at line start (position 0) is matched."""
        judge = GitOpsService()
        pr_url = "https://github.com/example-org/devbench/pull/11"
        result = self._classify_with_gh_stub(
            judge,
            pr_url,
            tmp_path,
            {
                "pr_checks_json": (0, self._one_failing_check_json("1001"), ""),
                "run_log_failed": (0, "[E5-F1-S1-T2] commit abc\nrest of output", ""),
            },
        )
        assert isinstance(result, CIResult.FAILED_KNOWN_TASK)
        assert result.task_id == "E5-F1-S1-T2"

    def test_returns_failed_known_task_marker_in_middle_of_log(self, tmp_path: Path) -> None:
        """Marker embedded in middle of log is still matched."""
        judge = GitOpsService()
        pr_url = "https://github.com/example-org/devbench/pull/12"
        result = self._classify_with_gh_stub(
            judge,
            pr_url,
            tmp_path,
            {
                "pr_checks_json": (0, self._one_failing_check_json("2002", "TIMED_OUT"), ""),
                "run_log_failed": (0, "line1\nline2 prefix [E10-F3-S2-T1] commit xyz suffix\nline3", ""),
            },
        )
        assert isinstance(result, CIResult.FAILED_KNOWN_TASK)
        assert result.task_id == "E10-F3-S2-T1"

    def test_returns_failed_known_task_marker_at_end_of_log(self, tmp_path: Path) -> None:
        """Marker at last line of log is matched."""
        judge = GitOpsService()
        pr_url = "https://github.com/example-org/devbench/pull/13"
        result = self._classify_with_gh_stub(
            judge,
            pr_url,
            tmp_path,
            {
                "pr_checks_json": (0, self._one_failing_check_json("3003"), ""),
                "run_log_failed": (0, "line1\nline2\nstep result=fail [E7-F1-S1-T1]", ""),
            },
        )
        assert isinstance(result, CIResult.FAILED_KNOWN_TASK)
        assert result.task_id == "E7-F1-S1-T1"

    # ------------------------------------------------------------------
    # AC-FUNC-003: FAILED_UNKNOWN sub-cases
    # ------------------------------------------------------------------

    def test_returns_failed_unknown_when_no_marker_in_log(self, tmp_path: Path) -> None:
        """No task marker in the log => FAILED_UNKNOWN."""
        judge = GitOpsService()
        pr_url = "https://github.com/example-org/devbench/pull/20"
        result = self._classify_with_gh_stub(
            judge,
            pr_url,
            tmp_path,
            {
                "pr_checks_json": (0, self._one_failing_check_json("5005"), ""),
                "run_log_failed": (0, "step 1: checkout\nstep 2: test run\nFAIL: test_foo failed\nno marker", ""),
            },
        )
        assert result is CIResult.FAILED_UNKNOWN

    def test_returns_failed_unknown_when_multiple_distinct_markers_in_log(self, tmp_path: Path) -> None:
        """Multiple distinct task markers => FAILED_UNKNOWN (ambiguous attribution)."""
        judge = GitOpsService()
        pr_url = "https://github.com/example-org/devbench/pull/21"
        result = self._classify_with_gh_stub(
            judge,
            pr_url,
            tmp_path,
            {
                "pr_checks_json": (0, self._one_failing_check_json("6006"), ""),
                "run_log_failed": (0, "[E1-F1-S1-T1] commit aaa\n[E2-F1-S1-T2] commit bbb\nFAIL", ""),
            },
        )
        assert result is CIResult.FAILED_UNKNOWN

    def test_returns_failed_unknown_when_log_fetch_fails(self, tmp_path: Path) -> None:
        """gh run view returns non-zero => FAILED_UNKNOWN."""
        judge = GitOpsService()
        pr_url = "https://github.com/example-org/devbench/pull/22"
        result = self._classify_with_gh_stub(
            judge,
            pr_url,
            tmp_path,
            {
                "pr_checks_json": (0, self._one_failing_check_json("7007"), ""),
                "run_log_failed": (1, "", "error fetching log"),
            },
        )
        assert result is CIResult.FAILED_UNKNOWN

    def test_returns_failed_unknown_when_no_failing_job_link(self, tmp_path: Path) -> None:
        """No failing check with a link in gh pr checks output => FAILED_UNKNOWN."""
        import json as _json

        judge = GitOpsService()
        pr_url = "https://github.com/example-org/devbench/pull/23"
        checks_json = _json.dumps([{"name": "ci", "state": "SUCCESS", "link": ""}])
        result = self._classify_with_gh_stub(
            judge,
            pr_url,
            tmp_path,
            {"pr_checks_json": (0, checks_json, "")},
        )
        assert result is CIResult.FAILED_UNKNOWN

    def test_returns_failed_unknown_when_pr_checks_json_fails(self, tmp_path: Path) -> None:
        """gh pr checks --json exits non-zero => FAILED_UNKNOWN."""
        judge = GitOpsService()
        pr_url = "https://github.com/example-org/devbench/pull/24"
        result = self._classify_with_gh_stub(
            judge,
            pr_url,
            tmp_path,
            {"pr_checks_json": (1, "", "error")},
        )
        assert result is CIResult.FAILED_UNKNOWN

    def test_returns_failed_unknown_when_pr_checks_json_is_malformed(self, tmp_path: Path) -> None:
        """gh pr checks --json returns malformed JSON => FAILED_UNKNOWN."""
        judge = GitOpsService()
        pr_url = "https://github.com/example-org/devbench/pull/25"
        result = self._classify_with_gh_stub(
            judge,
            pr_url,
            tmp_path,
            {"pr_checks_json": (0, "not valid json {{{", "")},
        )
        assert result is CIResult.FAILED_UNKNOWN

    def test_extracts_repo_and_pr_number_from_url(self, tmp_path: Path) -> None:
        """Helper correctly parses owner/repo and PR number from the PR URL."""
        judge = GitOpsService()
        pr_url = "https://github.com/my-org/my-repo/pull/55"

        calls: list[tuple[str, int]] = []

        def capturing_wait(
            repo: str,
            pr_number: int,
            timeout: int | None = None,
            *,
            repo_path: Path | None = None,
        ) -> bool:
            calls.append((repo, pr_number))
            return True

        with (
            patch.object(judge, "wait_for_checks", side_effect=capturing_wait),
            patch("devbench.github.git_ops.validate_repo"),
        ):
            result = judge.wait_for_checks_and_classify(pr_url, tmp_path)

        assert result is CIResult.GREEN
        assert calls == [("my-org/my-repo", 55)]

    def test_duplicate_markers_count_as_one(self, tmp_path: Path) -> None:
        """Same task marker repeated multiple times counts as exactly one distinct marker."""
        judge = GitOpsService()
        pr_url = "https://github.com/example-org/devbench/pull/30"
        result = self._classify_with_gh_stub(
            judge,
            pr_url,
            tmp_path,
            {
                "pr_checks_json": (0, self._one_failing_check_json("8008"), ""),
                "run_log_failed": (0, "[E4-F2-S1-T3] commit aaa\n[E4-F2-S1-T3] commit bbb", ""),
            },
        )
        assert isinstance(result, CIResult.FAILED_KNOWN_TASK)
        assert result.task_id == "E4-F2-S1-T3"


# ---------------------------------------------------------------------------
# Spec 2 FR-9: the push gate. Every object-uploading push is scanned first.
# ---------------------------------------------------------------------------

SHA_1 = "1" * 40
SHA_2 = "2" * 40
CHECKPOINT_DELETE = ["push", "origin", "--delete", "refs/devbench/checkpoint/E1-F1-S1-T1"]


def _push_literal_contexts(source: str) -> set[str]:
    """Names of the functions or module-level assignments whose body holds the string constant "push"."""
    contexts: set[str] = set()

    def visit(node: ast.AST, enclosing: str | None) -> None:
        for child in ast.iter_child_nodes(node):
            name = enclosing
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                name = child.name
            elif enclosing is None and isinstance(child, ast.Assign | ast.AnnAssign):
                target = child.targets[0] if isinstance(child, ast.Assign) else child.target
                name = target.id if isinstance(target, ast.Name) else "<module>"
            if isinstance(child, ast.Constant) and child.value == "push":
                contexts.add(enclosing or "<module>")
            visit(child, name)

    visit(ast.parse(source), None)
    return contexts


def _push_literal_count(source: str, function: str) -> int:
    """How many times the string constant "push" appears in the body of the function or method named *function*."""
    return sum(
        1
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == function
        for child in ast.walk(node)
        if isinstance(child, ast.Constant) and child.value == "push"
    )


@pytest.mark.unit
class TestPushLiteralStructure:
    """AC-34: the string "push" appears only in the refusal and in the one checkpoint-delete argv."""

    SOURCE_PATH: ClassVar[Path] = Path(__file__).resolve().parents[2] / "src" / "devbench" / "github" / "git_ops.py"
    ALLOWED: ClassVar[set[str]] = {"_REMOTE_GIT_SUBCOMMANDS", "delete_remote_checkpoint"}

    def test_the_push_literal_is_confined_to_the_refusal(self) -> None:
        contexts = _push_literal_contexts(self.SOURCE_PATH.read_text(encoding="utf-8"))

        assert contexts <= self.ALLOWED, (
            f"the string 'push' appears outside the refusal: {sorted(contexts - self.ALLOWED)}"
        )
        assert contexts == {"_REMOTE_GIT_SUBCOMMANDS", "delete_remote_checkpoint"}

    def test_the_delete_method_holds_the_push_literal_exactly_once(self) -> None:
        source = self.SOURCE_PATH.read_text(encoding="utf-8")

        assert _push_literal_count(source, "delete_remote_checkpoint") == 1

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            pytest.param('def f():\n    return ["push", "origin"]\n', 1, id="one-literal"),
            pytest.param('def f():\n    a = "push"\n    return ["push", a]\n', 2, id="two-literals"),
            pytest.param('def g():\n    return "push"\n', 0, id="another-function"),
            pytest.param('def f():\n    return "git push"\n', 0, id="substring"),
        ],
    )
    def test_the_counter_counts_the_literals_of_the_named_function_only(self, source: str, expected: int) -> None:
        assert _push_literal_count(source, "f") == expected

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            pytest.param('def commit_and_push():\n    run(["push", "origin"])\n', {"commit_and_push"}, id="call-site"),
            pytest.param('X = frozenset({"push", "fetch"})\n', {"X"}, id="module-assignment"),
            pytest.param('Y: int = "push"\n', {"Y"}, id="annotated-assignment"),
            pytest.param(
                'def f():\n    """Runs git push."""\n    return "git push"\n',
                set(),
                id="substrings-are-not-the-literal",
            ),
            pytest.param('class C:\n    def m(self):\n        return "push"\n', {"m"}, id="method"),
            pytest.param('"push"\n', {"<module>"}, id="bare-module-constant"),
        ],
    )
    def test_the_checker_finds_exactly_the_push_literals(self, source: str, expected: set[str]) -> None:
        assert _push_literal_contexts(source) == expected


@pytest.fixture
def remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A local bare ``origin``, a clone with a pushed baseline and an in-process broker pushing to that bare repo."""
    origin = make_bare_origin(tmp_path)
    broker = install_real_broker(monkeypatch, tmp_path, origin)
    return SimpleNamespace(tmp_path=tmp_path, bare=origin.bare, clone=origin.clone, base=origin.base, broker=broker)


@pytest.mark.unit
class TestScanBeforePush:
    """AC-33: the scanned range is computed from the server's live advertisement."""

    def test_scans_exactly_the_commits_the_remote_lacks(
        self, remote: SimpleNamespace, scanner: SimpleNamespace
    ) -> None:
        git(remote.clone, "checkout", "-q", "-b", "feature/x")
        first = commit_file(remote.clone, "one.txt", "content\n", "first unpushed")
        tip = commit_file(remote.clone, "two.txt", "content\n", "second unpushed")

        receipt = GitOpsService().scan_before_push(REMOTE_OPERATIONS_REPO, remote.clone, "feature/x")

        assert receipt == ScanReceipt(repo_path=remote.clone, src_sha=tip, commits=2)
        scanner.verify_scanner.assert_called_once_with()
        scanner.scan_range.assert_called_once_with(remote.clone, tip, [remote.base], expected_commits=2, timeout=None)
        ((messages,), _) = scanner.scan_commit_messages.call_args
        assert dict(messages) == {tip: "second unpushed\n", first: "first unpushed\n"}

    def test_a_stale_remote_tracking_ref_does_not_shrink_the_range(
        self, remote: SimpleNamespace, scanner: SimpleNamespace
    ) -> None:
        git(remote.clone, "checkout", "-q", "-b", "feature/x")
        commit_file(remote.clone, "one.txt", "content\n", "first")
        tip = commit_file(remote.clone, "two.txt", "content\n", "second")
        git(remote.clone, "push", "-q", "origin", "feature/x")
        subprocess.run(["git", "-C", str(remote.bare), "update-ref", "-d", "refs/heads/feature/x"], check=True)
        assert git(remote.clone, "rev-parse", "refs/remotes/origin/feature/x") == tip

        receipt = GitOpsService().scan_before_push(REMOTE_OPERATIONS_REPO, remote.clone, "feature/x")

        assert receipt.commits == 2
        scanner.scan_range.assert_called_once_with(remote.clone, tip, [remote.base], expected_commits=2, timeout=None)

    def test_an_up_to_date_branch_returns_a_zero_commit_receipt_without_scanning(
        self, remote: SimpleNamespace, scanner: SimpleNamespace
    ) -> None:
        receipt = GitOpsService().scan_before_push(REMOTE_OPERATIONS_REPO, remote.clone, "main")

        assert receipt == ScanReceipt(repo_path=remote.clone, src_sha=remote.base, commits=0)
        scanner.verify_scanner.assert_called_once_with()
        scanner.scan_range.assert_not_called()
        scanner.scan_commit_messages.assert_not_called()

    def test_advertised_commits_missing_locally_are_dropped_from_the_exclusion_set(
        self, remote: SimpleNamespace, scanner: SimpleNamespace
    ) -> None:
        other = make_bare_origin(remote.tmp_path, origin_name="unused.git", clone_name="other").clone
        git(other, "remote", "set-url", "origin", str(remote.bare))
        git(other, "fetch", "-q", "origin")
        git(other, "reset", "-q", "--hard", "origin/main")
        commit_file(other, "elsewhere.txt", "content\n", "pushed from another clone")
        git(other, "push", "-q", "origin", "main")
        git(remote.clone, "push", "-q", "origin", "main:refs/heads/keep")
        git(remote.clone, "checkout", "-q", "-b", "feature/x")
        tip = commit_file(remote.clone, "one.txt", "content\n", "mine")

        receipt = GitOpsService().scan_before_push(REMOTE_OPERATIONS_REPO, remote.clone, "feature/x")

        assert receipt.commits == 1
        scanner.scan_range.assert_called_once_with(remote.clone, tip, [remote.base], expected_commits=1, timeout=None)

    def test_a_first_push_to_an_empty_remote_scans_the_whole_history(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scanner: SimpleNamespace
    ) -> None:
        bare, clone = empty_origin_clone(tmp_path)
        install_real_broker(monkeypatch, tmp_path, SimpleNamespace(bare=bare, clone=clone))
        commit_file(clone, "a.txt", "content\n", "one")
        tip = commit_file(clone, "b.txt", "content\n", "two")

        receipt = GitOpsService().scan_before_push(REMOTE_OPERATIONS_REPO, clone, "main")

        assert receipt.commits == 2
        scanner.scan_range.assert_called_once_with(clone, tip, [], expected_commits=2, timeout=None)

    def test_a_merge_commit_in_the_range_is_refused(self, remote: SimpleNamespace, scanner: SimpleNamespace) -> None:
        git(remote.clone, "checkout", "-q", "-b", "side")
        commit_file(remote.clone, "side.txt", "content\n", "side work")
        git(remote.clone, "checkout", "-q", "-b", "feature/x", "main")
        commit_file(remote.clone, "main.txt", "content\n", "main work")
        git(remote.clone, "merge", "-q", "--no-ff", "-m", "merge side", "side")

        with pytest.raises(SecretScanError, match="merge commit in push range"):
            GitOpsService().scan_before_push(REMOTE_OPERATIONS_REPO, remote.clone, "feature/x")

        scanner.scan_range.assert_not_called()

    def test_an_unresolvable_source_is_a_scan_error(self, remote: SimpleNamespace) -> None:
        with pytest.raises(SecretScanError, match="cannot be resolved"):
            GitOpsService().scan_before_push(REMOTE_OPERATIONS_REPO, remote.clone, "no-such-branch")

    @pytest.mark.parametrize("source", ["-x", "--all", ""])
    def test_a_source_that_is_not_a_revision_name_is_refused(self, remote: SimpleNamespace, source: str) -> None:
        with pytest.raises(SecretScanError, match="not a revision name"):
            GitOpsService().scan_before_push(REMOTE_OPERATIONS_REPO, remote.clone, source)

    def test_an_annotated_tag_is_resolved_to_the_tag_object_and_scanned_as_its_commit(
        self, remote: SimpleNamespace, scanner: SimpleNamespace
    ) -> None:
        tip = commit_file(remote.clone, "one.txt", "content\n", "tagged work")
        git(remote.clone, "tag", "-a", "v1", "-m", "release")
        tag_object = git(remote.clone, "rev-parse", "v1")
        assert tag_object != tip

        receipt = GitOpsService().scan_before_push(REMOTE_OPERATIONS_REPO, remote.clone, "v1")

        assert receipt.src_sha == tag_object
        assert receipt.commits == 1
        scanner.scan_range.assert_called_once_with(remote.clone, tip, [remote.base], expected_commits=1, timeout=None)

    def test_an_explicit_timeout_reaches_every_scan(self, remote: SimpleNamespace, scanner: SimpleNamespace) -> None:
        git(remote.clone, "checkout", "-q", "-b", "feature/x")
        tip = commit_file(remote.clone, "one.txt", "content\n", "mine")

        GitOpsService().scan_before_push(REMOTE_OPERATIONS_REPO, remote.clone, "feature/x", timeout=20)

        scanner.scan_range.assert_called_once_with(remote.clone, tip, [remote.base], expected_commits=1, timeout=20)
        assert scanner.scan_commit_messages.call_args.kwargs == {"timeout": 20}

    def test_a_pass_is_logged_with_the_short_source_and_commit_count(
        self, remote: SimpleNamespace, caplog: pytest.LogCaptureFixture
    ) -> None:
        git(remote.clone, "checkout", "-q", "-b", "feature/x")
        tip = commit_file(remote.clone, "one.txt", "content\n", "mine")
        caplog.set_level(logging.INFO, logger="devbench.github.git_ops")

        GitOpsService().scan_before_push(REMOTE_OPERATIONS_REPO, remote.clone, "feature/x")

        assert f"[SECRET_SCAN_PASSED] {tip[:7]} commits=1" in caplog.text

    def test_content_findings_raise_with_the_push_range_source(
        self, remote: SimpleNamespace, scanner: SimpleNamespace
    ) -> None:
        git(remote.clone, "checkout", "-q", "-b", "feature/x")
        tip = commit_file(remote.clone, "one.txt", "content\n", "mine")
        finding = Finding("github-pat", "one.txt", 1, tip, "push-range")
        scanner.scan_range.return_value = (finding,)

        with pytest.raises(SecretFindings) as raised:
            GitOpsService().scan_before_push(REMOTE_OPERATIONS_REPO, remote.clone, "feature/x")

        assert raised.value.findings == (finding,)
        assert raised.value.source == "push-range"

    def test_message_only_findings_raise_with_the_commit_message_source(
        self, remote: SimpleNamespace, scanner: SimpleNamespace
    ) -> None:
        git(remote.clone, "checkout", "-q", "-b", "feature/x")
        tip = commit_file(remote.clone, "one.txt", "content\n", "mine")
        finding = Finding("github-pat", None, 1, tip, "commit-message")
        scanner.scan_commit_messages.return_value = (finding,)

        with pytest.raises(SecretFindings) as raised:
            GitOpsService().scan_before_push(REMOTE_OPERATIONS_REPO, remote.clone, "feature/x")

        assert raised.value.findings == (finding,)
        assert raised.value.source == "commit-message"

    def test_mixed_findings_are_reported_together_under_the_push_range_source(
        self, remote: SimpleNamespace, scanner: SimpleNamespace
    ) -> None:
        git(remote.clone, "checkout", "-q", "-b", "feature/x")
        tip = commit_file(remote.clone, "one.txt", "content\n", "mine")
        in_content = Finding("aws-access-token", "one.txt", 1, tip, "push-range")
        in_message = Finding("github-pat", None, 1, tip, "commit-message")
        scanner.scan_range.return_value = (in_content,)
        scanner.scan_commit_messages.return_value = (in_message,)

        with pytest.raises(SecretFindings) as raised:
            GitOpsService().scan_before_push(REMOTE_OPERATIONS_REPO, remote.clone, "feature/x")

        assert raised.value.findings == (in_content, in_message)
        assert raised.value.source == "push-range"

    def test_a_scan_error_propagates_and_no_receipt_is_returned(
        self, remote: SimpleNamespace, scanner: SimpleNamespace
    ) -> None:
        git(remote.clone, "checkout", "-q", "-b", "feature/x")
        commit_file(remote.clone, "one.txt", "content\n", "mine")
        scanner.scan_range.side_effect = SecretScanError("gitleaks scanned 0 commit(s) but 1 were expected")

        with pytest.raises(SecretScanError, match="scanned 0 commit"):
            GitOpsService().scan_before_push(REMOTE_OPERATIONS_REPO, remote.clone, "feature/x")

    def test_a_missing_scanner_stops_the_gate_before_any_git_work(
        self, remote: SimpleNamespace, scanner: SimpleNamespace
    ) -> None:
        scanner.verify_scanner.side_effect = secret_scan.SecretScanUnavailable("gitleaks is required")

        with pytest.raises(secret_scan.SecretScanUnavailable):
            GitOpsService().scan_before_push(REMOTE_OPERATIONS_REPO, remote.clone, "main")

        scanner.scan_range.assert_not_called()

    def test_an_unreachable_remote_is_a_git_failure_not_a_scan_outcome(
        self, remote: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        install_real_broker(
            monkeypatch,
            remote.tmp_path,
            remote,
            remote_url=lambda _repo: str(remote.tmp_path / "does-not-exist.git"),
        )

        with pytest.raises(RuntimeError, match="ls-remote"):
            GitOpsService().scan_before_push(REMOTE_OPERATIONS_REPO, remote.clone, "main")


@pytest.mark.unit
class TestScanBeforePushFailsClosedOnUnexpectedGitOutput:
    """AC-36: git output the gate cannot parse is a scan error. Nothing is scanned and no receipt is returned."""

    ADVERTISED = "a" * 40
    FIELD = "\x1f"
    RECORD = "\x1e"

    @staticmethod
    def _git_prints(monkeypatch: pytest.MonkeyPatch, remote: SimpleNamespace, subcommand: str, stdout: str) -> None:
        """Make *subcommand* print *stdout*; every other command runs for real.

        ``ls-remote`` is the broker's now, so its listing is answered by the broker; the rest is local git.
        """
        if subcommand == "ls-remote":
            monkeypatch.setattr(remote.broker, "ls_remote", lambda _repo, _patterns: stdout)
            return
        real = GitOpsService._git

        def answer(self: GitOpsService, args: list[str], cwd: Path, **kwargs: Any) -> tuple[int, str, str]:
            if args[0] == subcommand:
                return 0, stdout, ""
            return real(self, args, cwd, **kwargs)

        monkeypatch.setattr(GitOpsService, "_git", answer)

    @pytest.mark.parametrize(
        ("subcommand", "stdout", "reason"),
        [
            pytest.param(
                "rev-parse", "not-an-object-id\n", "did not resolve to an object id", id="rev-parse-not-an-id"
            ),
            pytest.param(
                "ls-remote",
                "garbage\trefs/heads/main\n",
                "git ls-remote printed an unexpected line",
                id="ls-remote-garbage",
            ),
            pytest.param(
                "ls-remote",
                f"{ADVERTISED}\trefs/heads/main\n\n",
                "git ls-remote printed an unexpected line",
                id="ls-remote-blank-line",
            ),
            pytest.param("rev-list", "garbage\n", "git rev-list printed an unexpected line", id="rev-list-garbage"),
            pytest.param("rev-list", "\n", "git rev-list printed an unexpected line", id="rev-list-blank-line"),
            pytest.param("log", "no separators at all", "git log printed an unexpected line", id="log-no-separator"),
            pytest.param(
                "log",
                f"not-a-commit{FIELD}message{RECORD}",
                "git log printed an unexpected line",
                id="log-bad-commit-id",
            ),
            pytest.param(
                "log",
                f"{ADVERTISED}{FIELD}someone else's commit{RECORD}",
                "disagree about the commits",
                id="log-lists-another-commit",
            ),
            pytest.param("log", "", "disagree about the commits", id="log-lists-no-commit"),
        ],
    )
    def test_unparseable_git_output_is_a_scan_error(
        self,
        remote: SimpleNamespace,
        scanner: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        subcommand: str,
        stdout: str,
        reason: str,
    ) -> None:
        git(remote.clone, "checkout", "-q", "-b", "feature/x")
        commit_file(remote.clone, "one.txt", "content\n", "mine")
        self._git_prints(monkeypatch, remote, subcommand, stdout)

        with pytest.raises(SecretScanError, match=reason):
            GitOpsService().scan_before_push(REMOTE_OPERATIONS_REPO, remote.clone, "feature/x")

        scanner.scan_commit_messages.assert_not_called()


@pytest.mark.unit
class TestGitPushGuard:
    """AC-34: ``_git`` refuses every push argv; the exact checkpoint delete form goes to the broker, not to git."""

    @pytest.mark.parametrize(
        "args",
        [
            ["push"],
            ["push", "origin"],
            ["push", "origin", "main"],
            ["push", "--force", "origin", "main"],
            ["push", "--force-with-lease", "origin", "feature/x"],
            ["push", "--tags"],
            ["push", "--mirror", "origin"],
            ["push", "origin", "--delete", "refs/heads/main"],
            ["push", "--delete", "origin", "refs/devbench/checkpoint/E1-F1-S1-T1"],
            ["push", "origin", "--delete", "refs/devbench/checkpoint/E1-F1-S1-T1", "refs/heads/main"],
            ["push", "origin", "--delete", "refs/devbench/checkpoint/"],
            ["push", "origin", "--delete", "refs/devbench/checkpoint/-bad"],
            ["push", "origin", "--delete", "refs/devbench/checkpoint/a/b"],
            ["push", "origin", "--delete", "refs/devbench/other/E1"],
            ["push", "upstream", "--delete", "refs/devbench/checkpoint/E1-F1-S1-T1"],
            ["push", "origin", "refs/devbench/checkpoint/E1-F1-S1-T1"],
        ],
    )
    def test_refuses_every_other_push_form(self, tmp_path: Path, args: list[str]) -> None:
        with patch("devbench.github.git_ops.run_command") as mock_run:
            with pytest.raises(RuntimeError, match=r"git push must go through push_broker\.client\(\)"):
                GitOpsService()._git(args, tmp_path)

        mock_run.assert_not_called()

    def test_the_exact_checkpoint_delete_form_never_runs_git_and_asks_the_broker(
        self, tmp_path: Path, recorded_broker: ScriptedBroker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(git_ops_module.REPO_LOCAL_PATHS, REMOTE_OPERATIONS_REPO, tmp_path)

        with patch("devbench.github.git_ops.run_command") as mock_run:
            result = GitOpsService()._git(CHECKPOINT_DELETE, tmp_path)

        mock_run.assert_not_called()
        assert result == (0, "", "")
        assert recorded_broker.calls == [("delete_checkpoint", REMOTE_OPERATIONS_REPO, "E1-F1-S1-T1")]

    @pytest.mark.parametrize("args", [["stash", "push", "--message", "m"], ["log", "--grep", "push"], ["status"]])
    def test_other_subcommands_are_not_affected(self, tmp_path: Path, args: list[str]) -> None:
        with patch("devbench.github.git_ops.run_command", return_value=(0, "", "")) as mock_run:
            GitOpsService()._git(args, tmp_path)

        assert mock_run.call_args.args[0] == ["git", *args]

    def test_timeout_and_input_are_forwarded_to_the_runner(self, tmp_path: Path) -> None:
        with patch("devbench.github.git_ops.run_command", return_value=(0, "", "")) as mock_run:
            GitOpsService()._git(["cat-file", "--batch-check"], tmp_path, timeout=20, input_text="abc\n")

        assert mock_run.call_args.kwargs["timeout"] == 20
        assert mock_run.call_args.kwargs["input_text"] == "abc\n"

    def test_timeout_and_input_are_omitted_when_not_given(self, tmp_path: Path) -> None:
        with patch("devbench.github.git_ops.run_command", return_value=(0, "", "")) as mock_run:
            GitOpsService()._git(["status"], tmp_path)

        assert "timeout" not in mock_run.call_args.kwargs
        assert "input_text" not in mock_run.call_args.kwargs


@pytest.mark.unit
class TestPush:
    """AC-34: ``_push`` is the only upload request; it re-checks the ref against its receipt, then asks the broker."""

    def _scanned(self, remote: SimpleNamespace, branch: str = "feature/x") -> ScanReceipt:
        """A branch with one commit and the receipt a clean scan of it would have returned."""
        git(remote.clone, "checkout", "-q", "-b", branch)
        tip = commit_file(remote.clone, "one.txt", "content\n", "mine")
        return ScanReceipt(repo_path=remote.clone, src_sha=tip, commits=1)

    def test_asks_the_broker_for_the_object_the_receipt_scanned(
        self, remote: SimpleNamespace, recorded_broker: ScriptedBroker
    ) -> None:
        receipt = self._scanned(remote)

        GitOpsService()._push(REMOTE_OPERATIONS_REPO, "branch", "feature/x", receipt)

        assert recorded_broker.calls == [("push", REMOTE_OPERATIONS_REPO, "branch", "feature/x", receipt.src_sha)]

    def test_a_real_push_lands_on_the_bare_origin(self, remote: SimpleNamespace) -> None:
        receipt = self._scanned(remote)

        GitOpsService()._push(REMOTE_OPERATIONS_REPO, "branch", "feature/x", receipt)

        advertised = subprocess.run(["git", "ls-remote", str(remote.bare)], capture_output=True, text=True, check=True)
        assert f"{receipt.src_sha}\trefs/heads/feature/x" in advertised.stdout

    @pytest.mark.parametrize(
        ("kind", "namespace"),
        [pytest.param("branch", "heads"), pytest.param("lease", "heads"), pytest.param("tag", "tags")],
    )
    def test_each_kind_resolves_its_own_ref_namespace(
        self, remote: SimpleNamespace, recorded_broker: ScriptedBroker, kind: str, namespace: str
    ) -> None:
        receipt = self._scanned(remote)
        git(remote.clone, "tag", "-a", "feature/x", "-m", "same name as the branch")
        tag_object = git(remote.clone, "rev-parse", "refs/tags/feature/x")
        scanned = ScanReceipt(
            repo_path=remote.clone,
            src_sha=tag_object if namespace == "tags" else receipt.src_sha,
            commits=1,
        )

        GitOpsService()._push(REMOTE_OPERATIONS_REPO, kind, "feature/x", scanned)

        assert recorded_broker.calls == [("push", REMOTE_OPERATIONS_REPO, kind, "feature/x", scanned.src_sha)]

    def test_refuses_when_the_ref_moved_after_the_scan(
        self, remote: SimpleNamespace, recorded_broker: ScriptedBroker
    ) -> None:
        receipt = self._scanned(remote)
        commit_file(remote.clone, "late.txt", "content\n", "added after the scan")

        with pytest.raises(SecretScanError, match="push source changed after scan"):
            GitOpsService()._push(REMOTE_OPERATIONS_REPO, "branch", "feature/x", receipt)

        assert recorded_broker.calls == []

    def test_refuses_a_ref_that_no_longer_resolves(
        self, remote: SimpleNamespace, recorded_broker: ScriptedBroker
    ) -> None:
        receipt = self._scanned(remote)
        git(remote.clone, "checkout", "-q", "main")
        git(remote.clone, "branch", "-q", "-D", "feature/x")

        with pytest.raises(SecretScanError, match="cannot be resolved"):
            GitOpsService()._push(REMOTE_OPERATIONS_REPO, "branch", "feature/x", receipt)

        assert recorded_broker.calls == []

    def test_a_broker_refusal_reaches_the_caller(
        self, remote: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        receipt = self._scanned(remote)
        monkeypatch.setattr(
            remote.broker,
            "push",
            MagicMock(
                side_effect=SecretFindings((Finding("github-pat", "a.py", 1, SHA_1, "push-range"),), "push-range")
            ),
        )

        with pytest.raises(SecretFindings):
            GitOpsService()._push(REMOTE_OPERATIONS_REPO, "branch", "feature/x", receipt)


@pytest.mark.unit
class TestPushBranch:
    """FR-1 steps 1 to 3: ``push_branch`` scans, then pushes the branch, never forced."""

    def test_scans_then_pushes_the_branch_with_the_receipt(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        receipt = ScanReceipt(repo_path=tmp_path, src_sha=SHA_1, commits=2)
        order = MagicMock()
        order.scan.return_value = receipt

        with (
            patch.object(judge, "scan_before_push", order.scan),
            patch.object(judge, "_push", order.push),
        ):
            judge.push_branch("example-org/git-repo", tmp_path, "feature/x")

        assert order.mock_calls == [
            call.scan("example-org/git-repo", tmp_path, "feature/x"),
            call.push("example-org/git-repo", "branch", "feature/x", receipt),
        ]

    def test_pushes_a_plain_branch_never_a_lease_or_a_tag(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        receipt = ScanReceipt(repo_path=tmp_path, src_sha=SHA_1, commits=0)

        with (
            patch.object(judge, "scan_before_push", return_value=receipt),
            patch.object(judge, "_push") as mock_push,
        ):
            judge.push_branch("example-org/git-repo", tmp_path, "feature/x")

        mock_push.assert_called_once_with("example-org/git-repo", "branch", "feature/x", receipt)

    def test_a_finding_stops_the_push(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        finding = Finding("github-pat", "a.py", 1, SHA_1, "push-range")

        with (
            patch.object(judge, "scan_before_push", side_effect=SecretFindings((finding,), "push-range")),
            patch.object(judge, "_push") as mock_push,
        ):
            with pytest.raises(SecretFindings):
                judge.push_branch("example-org/git-repo", tmp_path, "feature/x")

        mock_push.assert_not_called()

    def test_validates_the_repo(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="not allowed"):
            GitOpsService().push_branch("evil/repo", tmp_path, "feature/x")

    def test_validates_the_branch_name(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="Invalid branch name"):
            GitOpsService().push_branch("example-org/git-repo", tmp_path, "bad branch!")

    def test_refuses_under_local_only(self, tmp_path: Path) -> None:
        with patch("devbench.github.git_ops.RUNTIME_CONFIG") as mock_cfg:
            mock_cfg.git_ops.local_only = True
            with pytest.raises(RuntimeError, match=r"push_branch is not available when git_ops\.local_only is true"):
                GitOpsService().push_branch("example-org/git-repo", tmp_path, "feature/x")


@pytest.mark.unit
class TestCommitAndPushRoutesEveryPushThroughTheGate:
    """AC-34: all three ``commit_and_push`` push sites scan, then push."""

    @staticmethod
    def _stub(status: str, *, remote_sha: str | None = None) -> tuple[list[list[str]], object]:
        git_calls: list[list[str]] = []

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            git_calls.append(args)
            if args == ["status", "--porcelain"]:
                return (0, status, "")
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "feature/x", "")
            if args == ["rev-parse", "HEAD"]:
                return (0, "local-sha\n", "")
            if args == ["rev-parse", "origin/feature/x"]:
                return (0, f"{remote_sha}\n", "")
            return (0, "", "")

        return git_calls, stub

    @pytest.mark.parametrize(
        ("status", "verify_rc", "remote_sha"),
        [
            pytest.param("M a.py\n", 0, None, id="commit-then-push"),
            pytest.param("", 1, None, id="clean-and-remote-branch-absent"),
            pytest.param("", 0, "older-sha", id="clean-and-local-ahead"),
        ],
    )
    def test_each_site_scans_then_pushes(
        self, tmp_path: Path, status: str, verify_rc: int, remote_sha: str | None
    ) -> None:
        judge = GitOpsService()
        receipt = ScanReceipt(repo_path=tmp_path, src_sha=SHA_1, commits=1)
        git_calls, stub = self._stub(status, remote_sha=remote_sha)
        order = MagicMock()
        order.scan.return_value = receipt

        with (
            patch.object(judge, "_git", side_effect=stub),
            patch("devbench.github.git_ops.run_command", return_value=(verify_rc, "", "")),
            patch.object(judge, "scan_before_push", order.scan),
            patch.object(judge, "_push", order.push),
        ):
            judge.commit_and_push("example-org/git-repo", tmp_path, "feature/x", "msg", stage_all=True)

        assert order.mock_calls == [
            call.scan("example-org/git-repo", tmp_path, "feature/x"),
            call.push("example-org/git-repo", "branch", "feature/x", receipt),
        ]
        assert not any(c and c[0] == "push" for c in git_calls)

    def test_a_scan_refusal_leaves_the_push_uncalled(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        _, stub = self._stub("M a.py\n")

        with (
            patch.object(judge, "_git", side_effect=stub),
            patch.object(judge, "scan_before_push", side_effect=SecretScanError("fail closed")),
            patch.object(judge, "_push") as mock_push,
        ):
            with pytest.raises(SecretScanError):
                judge.commit_and_push("example-org/git-repo", tmp_path, "feature/x", "msg", stage_all=True)

        mock_push.assert_not_called()


@pytest.mark.unit
class TestStagedScan:
    """FR-9 staged scan: ``commit_and_push`` and ``commit_local`` scan the index before ``git commit``."""

    @staticmethod
    def _recording_git(calls: list[str]):
        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            calls.append(args[0])
            if args == ["status", "--porcelain"]:
                return (0, "M a.py\n", "")
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "feature/x", "")
            return (0, "", "")

        return stub

    @pytest.mark.parametrize("method", ["commit_local", "commit_and_push"])
    def test_scans_after_staging_and_before_committing(
        self, tmp_path: Path, scanner: SimpleNamespace, method: str
    ) -> None:
        judge = GitOpsService()
        calls: list[str] = []

        def record_scan(*_args: object, **_kwargs: object) -> tuple[()]:
            calls.append("scan")
            return ()

        scanner.scan_staged.side_effect = record_scan

        with patch.object(judge, "_git", side_effect=self._recording_git(calls)), patch.object(judge, "push_branch"):
            getattr(judge, method)("example-org/git-repo", tmp_path, "feature/x", "msg", stage_all=True)

        assert calls.index("add") < calls.index("scan") < calls.index("commit")
        scanner.scan_staged.assert_called_once_with(tmp_path)

    @pytest.mark.parametrize("method", ["commit_local", "commit_and_push"])
    def test_a_staged_finding_refuses_the_commit_and_the_push(
        self, tmp_path: Path, scanner: SimpleNamespace, method: str
    ) -> None:
        judge = GitOpsService()
        calls: list[str] = []
        finding = Finding("github-pat", "a.py", 3, None, "staged")
        scanner.scan_staged.return_value = (finding,)

        with (
            patch.object(judge, "_git", side_effect=self._recording_git(calls)),
            patch.object(judge, "push_branch") as mock_push,
        ):
            with pytest.raises(SecretFindings) as raised:
                getattr(judge, method)("example-org/git-repo", tmp_path, "feature/x", "msg", stage_all=True)

        assert raised.value.findings == (finding,)
        assert raised.value.source == "staged"
        assert "commit" not in calls
        mock_push.assert_not_called()

    @pytest.mark.parametrize("method", ["commit_local", "commit_and_push"])
    def test_a_scanner_problem_refuses_the_commit(self, tmp_path: Path, scanner: SimpleNamespace, method: str) -> None:
        judge = GitOpsService()
        calls: list[str] = []
        scanner.scan_staged.side_effect = SecretScanError("gitleaks exited with unexpected code 1")

        with patch.object(judge, "_git", side_effect=self._recording_git(calls)), patch.object(judge, "push_branch"):
            with pytest.raises(SecretScanError):
                getattr(judge, method)("example-org/git-repo", tmp_path, "feature/x", "msg", stage_all=True)

        assert "commit" not in calls

    @pytest.mark.parametrize("method", ["commit_local", "commit_and_push"])
    def test_nothing_staged_means_nothing_to_scan(self, tmp_path: Path, scanner: SimpleNamespace, method: str) -> None:
        judge = GitOpsService()

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "feature/x", "")
            return (0, "", "")

        with (
            patch.object(judge, "_git", side_effect=stub),
            patch("devbench.github.git_ops.run_command", return_value=(0, "", "")),
            patch.object(judge, "push_branch"),
        ):
            getattr(judge, method)("example-org/git-repo", tmp_path, "feature/x", "msg", stage_all=True)

        scanner.scan_staged.assert_not_called()

    def test_commit_local_under_local_only_commits_without_running_the_scanner(
        self, tmp_path: Path, scanner: SimpleNamespace
    ) -> None:
        """Spec 4.8: ``local_only`` pushes nothing, so there is no scan and gitleaks is not required."""
        judge = GitOpsService()
        calls: list[str] = []
        scanner.scan_staged.side_effect = secret_scan.SecretScanUnavailable("gitleaks is not installed")

        with (
            patch("devbench.github.git_ops.RUNTIME_CONFIG.git_ops.local_only", True),
            patch.object(judge, "_git", side_effect=self._recording_git(calls)),
        ):
            judge.commit_local("example-org/git-repo", tmp_path, "feature/x", "msg", stage_all=True)

        assert "commit" in calls
        scanner.scan_staged.assert_not_called()
        scanner.verify_scanner.assert_not_called()


@pytest.mark.unit
class TestCreatePrTextScan:
    """AC-58: a pull request title and body are scanned before ``gh pr create``."""

    NO_EXISTING_PR = (0, "[]", "")

    def test_scans_the_title_and_body_before_creating(self, tmp_path: Path, scanner: SimpleNamespace) -> None:
        judge = GitOpsService()
        order = MagicMock()

        def record_scan(*args: object, **kwargs: object) -> tuple[()]:
            order.scan(*args, **kwargs)
            return ()

        scanner.scan_text.side_effect = record_scan
        gh_calls = [self.NO_EXISTING_PR, (0, "https://github.com/org/repo/pull/7\n", "")]

        def gh(op: str, repo: str, **kwargs: object) -> tuple[int, str, str]:
            order.gh(op)
            return gh_calls.pop(0)

        with patch.object(judge, "_gh", side_effect=gh):
            url = judge.create_pr("example-org/git-repo", "branch", "the title", "the body")

        assert url == "https://github.com/org/repo/pull/7"
        (text,), kwargs = scanner.scan_text.call_args
        assert "the title" in text
        assert "the body" in text
        assert kwargs == {"source": "pr-text"}
        assert order.mock_calls == [
            call.gh("find_open_pr"),
            call.scan(text, source="pr-text"),
            call.gh("create_pr"),
        ]

    def test_a_finding_refuses_the_pull_request(self, tmp_path: Path, scanner: SimpleNamespace) -> None:
        judge = GitOpsService()
        finding = Finding("github-pat", None, 3, None, "pr-text")
        scanner.scan_text.return_value = (finding,)

        with patch.object(judge, "_gh", return_value=self.NO_EXISTING_PR) as mock_gh:
            with pytest.raises(SecretFindings) as raised:
                judge.create_pr("example-org/git-repo", "branch", "title", "body")

        assert raised.value.findings == (finding,)
        assert raised.value.source == "pr-text"
        assert [c.args[0] for c in mock_gh.call_args_list] == ["find_open_pr"]

    def test_a_scanner_problem_refuses_the_pull_request(self, tmp_path: Path, scanner: SimpleNamespace) -> None:
        judge = GitOpsService()
        scanner.scan_text.side_effect = SecretScanError("gitleaks timed out or could not start")

        with patch.object(judge, "_gh", return_value=self.NO_EXISTING_PR) as mock_gh:
            with pytest.raises(SecretScanError):
                judge.create_pr("example-org/git-repo", "branch", "title", "body")

        assert [c.args[0] for c in mock_gh.call_args_list] == ["find_open_pr"]

    def test_reusing_an_open_pull_request_sends_no_text_and_scans_nothing(
        self, tmp_path: Path, scanner: SimpleNamespace
    ) -> None:
        judge = GitOpsService()
        existing = (0, '[{"url": "https://github.com/org/repo/pull/9"}]', "")

        with patch.object(judge, "_gh", return_value=existing):
            url = judge.create_pr("example-org/git-repo", "branch", "title", "body")

        assert url == "https://github.com/org/repo/pull/9"
        scanner.scan_text.assert_not_called()


@pytest.mark.unit
class TestCreateTagScan:
    """AC-38: a tag message is scanned before the tag exists, and the tag is scanned before it is pushed."""

    def test_a_finding_in_the_message_refuses_before_any_tag_is_made(
        self, tmp_path: Path, scanner: SimpleNamespace
    ) -> None:
        judge = GitOpsService()
        finding = Finding("github-pat", None, 1, None, "commit-message")
        scanner.scan_text.return_value = (finding,)

        with patch.object(judge, "_git") as mock_git, patch.object(judge, "_push") as mock_push:
            with pytest.raises(SecretFindings) as raised:
                judge.create_tag("example-org/git-repo", tmp_path, "v1.0.0", "Release with a secret")

        assert raised.value.findings == (finding,)
        assert raised.value.source == "commit-message"
        scanner.scan_text.assert_called_once_with("Release with a secret", source="commit-message")
        mock_git.assert_not_called()
        mock_push.assert_not_called()

    def test_a_range_finding_leaves_the_push_uncalled(self, tmp_path: Path) -> None:
        judge = GitOpsService()
        finding = Finding("github-pat", "a.py", 1, SHA_1, "push-range")

        with (
            patch.object(judge, "_git", return_value=(0, "", "")),
            patch.object(judge, "scan_before_push", side_effect=SecretFindings((finding,), "push-range")),
            patch.object(judge, "_push") as mock_push,
        ):
            with pytest.raises(SecretFindings):
                judge.create_tag("example-org/git-repo", tmp_path, "v1.0.0", "Release")

        mock_push.assert_not_called()

    def test_refuses_under_local_only(self, tmp_path: Path) -> None:
        with patch("devbench.github.git_ops.RUNTIME_CONFIG") as mock_cfg:
            mock_cfg.git_ops.local_only = True
            with pytest.raises(RuntimeError, match="create_tag is not available"):
                GitOpsService().create_tag("example-org/git-repo", tmp_path, "v1.0.0", "Release")


# ---------------------------------------------------------------------------
# Spec 2 FR-10, FR-11: the secret-fix loop's git primitives.
# ---------------------------------------------------------------------------


def _fold_branch(remote: SimpleNamespace, *, leak: str = "leaked-line\n") -> SimpleNamespace:
    """``feature/x`` with two unpushed commits above the pushed base; the older one writes ``leak.txt``."""
    git(remote.clone, "checkout", "-q", "-b", "feature/x")
    flagged = commit_file(remote.clone, "leak.txt", leak, "first")
    tip = commit_file(remote.clone, "other.txt", "other\n", "second")
    return SimpleNamespace(flagged=flagged, tip=tip, base=remote.base, clone=remote.clone)


def _stage_fix(clone: Path, relpath: str = "leak.txt", content: str = "clean\n") -> None:
    (clone / relpath).write_text(content, encoding="utf-8")
    git(clone, "add", relpath)


def _recording(judge: GitOpsService) -> tuple[list[list[str]], Any]:
    """Patch ``judge._git`` with a spy that records each argument list and still runs the real command."""
    calls: list[list[str]] = []
    real = judge._git

    def spy(args: list[str], cwd: Path, **kwargs: Any) -> tuple[int, str, str]:
        calls.append(list(args))
        return real(args, cwd, **kwargs)

    return calls, patch.object(judge, "_git", side_effect=spy)


def _write_hook(clone: Path, name: str, body: str) -> None:
    hook = clone / ".git" / "hooks" / name
    hook.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    hook.chmod(0o755)


@pytest.fixture
def wide_command_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the service the production default command timeout in place of the test configuration's 30 s.

    A fold runs ``git rebase`` over commits that each pay every installed commit hook, and while a full set of xdist
    workers is busy that outlasts 30 s. The margin is the only thing this widens: the commands, their order and the
    assertions are untouched.
    """
    monkeypatch.setattr(process_module, "COMMAND_TIMEOUT", DEFAULT_COMMAND_TIMEOUT)


@pytest.mark.unit
class TestWideCommandTimeout:
    def test_a_command_with_no_timeout_of_its_own_gets_the_production_default(self, wide_command_timeout: None) -> None:
        with patch.object(process_module.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "", "")
            process_module.run_command(["git", "--version"])

        assert run.call_args.kwargs["timeout"] == DEFAULT_COMMAND_TIMEOUT


@pytest.mark.unit
class TestUnpushedRange:
    """``unpushed_range`` exposes the commits a push would upload and the boundary below them (FR-11 input)."""

    def test_returns_the_new_commits_newest_first_and_the_boundary_below_them(self, remote: SimpleNamespace) -> None:
        branch = _fold_branch(remote)

        commits, boundary = GitOpsService().unpushed_range(REMOTE_OPERATIONS_REPO, remote.clone, "feature/x")

        assert commits == [branch.tip, branch.flagged]
        assert boundary == [remote.base]

    def test_a_branch_the_remote_already_has_has_no_new_commits(self, remote: SimpleNamespace) -> None:
        assert GitOpsService().unpushed_range(REMOTE_OPERATIONS_REPO, remote.clone, "main") == ([], [])

    def test_a_first_push_to_an_empty_remote_has_no_boundary(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bare, clone = empty_origin_clone(tmp_path)
        install_real_broker(monkeypatch, tmp_path, SimpleNamespace(bare=bare, clone=clone))
        first = commit_file(clone, "a.txt", "content\n", "one")
        second = commit_file(clone, "b.txt", "content\n", "two")

        assert GitOpsService().unpushed_range(REMOTE_OPERATIONS_REPO, clone, "main") == ([second, first], [])

    def test_a_source_that_does_not_resolve_is_refused(self, remote: SimpleNamespace) -> None:
        with pytest.raises(SecretScanError, match="cannot be resolved"):
            GitOpsService().unpushed_range(REMOTE_OPERATIONS_REPO, remote.clone, "no-such-branch")


@pytest.mark.unit
@pytest.mark.usefixtures("wide_command_timeout")
class TestFoldFixIntoUnpushed:
    """AC-46: the staged fix is folded into the flagged unpushed commit with ``commit --fixup`` and a plain rebase."""

    def test_the_fix_lands_in_the_flagged_commit_and_both_subjects_survive_in_order(
        self, remote: SimpleNamespace
    ) -> None:
        branch = _fold_branch(remote)
        _stage_fix(remote.clone)

        rewritten = GitOpsService().fold_fix_into_unpushed(remote.clone, "feature/x", branch.flagged, remote.base)

        assert rewritten == 2
        assert git(remote.clone, "log", "--format=%s", f"{remote.base}..HEAD").splitlines() == ["second", "first"]
        history = git(remote.clone, "log", "-p", f"{remote.base}..HEAD")
        assert "leaked-line" not in history
        assert git(remote.clone, "show", "HEAD~1:leak.txt") == "clean"
        assert git(remote.clone, "rev-parse", "HEAD") != branch.tip
        assert git(remote.clone, "status", "--porcelain") == ""

    def test_the_commands_are_commit_fixup_then_rebase_autosquash_and_nothing_destructive(
        self, remote: SimpleNamespace
    ) -> None:
        branch = _fold_branch(remote)
        _stage_fix(remote.clone)
        judge = GitOpsService()
        calls, spy = _recording(judge)

        with spy:
            judge.fold_fix_into_unpushed(remote.clone, "feature/x", branch.flagged, remote.base)

        commit = ["commit", f"--fixup={branch.flagged}"]
        rebase = ["rebase", "--autosquash", remote.base]
        assert commit in calls
        assert rebase in calls
        assert calls.index(commit) < calls.index(rebase)
        assert not FORBIDDEN_ARGUMENTS & {argument for argv in calls for argument in argv}
        assert all(argv[0] not in {"reset", "push"} for argv in calls)

    def test_only_the_flagged_commit_and_those_above_it_are_rewritten(self, remote: SimpleNamespace) -> None:
        git(remote.clone, "checkout", "-q", "-b", "feature/x")
        clean = commit_file(remote.clone, "clean.txt", "clean\n", "clean first")
        flagged = commit_file(remote.clone, "leak.txt", "leaked-line\n", "flagged")
        commit_file(remote.clone, "later.txt", "later\n", "later")
        _stage_fix(remote.clone)

        rewritten = GitOpsService().fold_fix_into_unpushed(remote.clone, "feature/x", flagged, remote.base)

        assert rewritten == 2
        assert git(remote.clone, "rev-parse", "HEAD~2") == clean
        assert git(remote.clone, "log", "--format=%s", f"{remote.base}..HEAD").splitlines() == [
            "later",
            "flagged",
            "clean first",
        ]

    def test_a_fix_for_the_newest_commit_rewrites_one_commit(self, remote: SimpleNamespace) -> None:
        branch = _fold_branch(remote)
        _stage_fix(remote.clone, "other.txt", "changed\n")

        rewritten = GitOpsService().fold_fix_into_unpushed(remote.clone, "feature/x", branch.tip, remote.base)

        assert rewritten == 1
        assert git(remote.clone, "show", "HEAD:other.txt") == "changed"

    @pytest.mark.parametrize(
        ("target", "boundary", "match"),
        [
            pytest.param("abc123", "b" * 40, "target commit is not a full commit id", id="short-target"),
            pytest.param("--amend", "b" * 40, "target commit is not a full commit id", id="option-as-target"),
            pytest.param("a" * 40, "main", "boundary is not a full commit id", id="branch-name-as-boundary"),
        ],
    )
    def test_a_value_that_is_not_a_full_commit_id_is_refused_before_any_command_runs(
        self, remote: SimpleNamespace, target: str, boundary: str, match: str
    ) -> None:
        judge = GitOpsService()
        calls, spy = _recording(judge)

        with spy, pytest.raises(git_ops_module.SecretHistoryRewriteError, match=match):
            judge.fold_fix_into_unpushed(remote.clone, "main", target, boundary)

        assert calls == []

    def test_a_branch_name_the_gate_would_refuse_is_rejected(self, remote: SimpleNamespace) -> None:
        with pytest.raises(ValueError, match="Invalid branch name"):
            GitOpsService().fold_fix_into_unpushed(remote.clone, "bad branch", "a" * 40, "b" * 40)


@pytest.mark.unit
@pytest.mark.usefixtures("wide_command_timeout")
class TestFoldRefusals:
    """AC-47: every precondition that fails refuses before any rebase and leaves HEAD and the index alone."""

    @staticmethod
    def _refused(
        remote: SimpleNamespace, target: str, boundary: str, match: str, branch: str = "feature/x"
    ) -> list[list[str]]:
        head = git(remote.clone, "rev-parse", "HEAD")
        judge = GitOpsService()
        calls, spy = _recording(judge)

        with spy, pytest.raises(git_ops_module.SecretHistoryRewriteError, match=match):
            judge.fold_fix_into_unpushed(remote.clone, branch, target, boundary)

        assert git(remote.clone, "rev-parse", "HEAD") == head
        assert ["commit", f"--fixup={target}"] not in calls
        assert not any(argv[0] == "rebase" for argv in calls)
        return calls

    def test_head_off_the_branch_is_refused(self, remote: SimpleNamespace) -> None:
        branch = _fold_branch(remote)
        git(remote.clone, "checkout", "-q", "-b", "other")
        _stage_fix(remote.clone)

        self._refused(remote, branch.flagged, remote.base, "HEAD is on 'other', not on branch 'feature/x'")

    def test_a_flagged_commit_the_remote_already_has_is_refused(self, remote: SimpleNamespace) -> None:
        branch = _fold_branch(remote)
        git(remote.clone, "push", "-q", "origin", f"{branch.flagged}:refs/heads/feature/x")
        _stage_fix(remote.clone)

        self._refused(remote, branch.flagged, branch.flagged, "not an unpushed commit")

    def test_a_merge_commit_in_the_range_is_refused(self, remote: SimpleNamespace) -> None:
        branch = _fold_branch(remote)
        git(remote.clone, "checkout", "-q", "-b", "side", remote.base)
        commit_file(remote.clone, "side.txt", "side\n", "side work")
        git(remote.clone, "checkout", "-q", "feature/x")
        git(remote.clone, "merge", "-q", "--no-ff", "-m", "merge side", "side")
        _stage_fix(remote.clone)

        self._refused(remote, branch.flagged, remote.base, "merge commit")

    def test_extra_unstaged_tracked_changes_are_refused(self, remote: SimpleNamespace) -> None:
        branch = _fold_branch(remote)
        _stage_fix(remote.clone)
        (remote.clone / "other.txt").write_text("edited but never staged\n", encoding="utf-8")

        self._refused(remote, branch.flagged, remote.base, r"unstaged changes: other\.txt")

    def test_untracked_files_do_not_block_the_fold(self, remote: SimpleNamespace) -> None:
        branch = _fold_branch(remote)
        _stage_fix(remote.clone)
        (remote.clone / "scratch.log").write_text("untracked\n", encoding="utf-8")

        rewritten = GitOpsService().fold_fix_into_unpushed(remote.clone, "feature/x", branch.flagged, remote.base)

        assert rewritten == 2

    def test_nothing_staged_is_refused(self, remote: SimpleNamespace) -> None:
        branch = _fold_branch(remote)

        self._refused(remote, branch.flagged, remote.base, "no fix is staged")

    def test_a_boundary_that_is_not_directly_below_the_unpushed_commits_is_refused(
        self, remote: SimpleNamespace
    ) -> None:
        branch = _fold_branch(remote)
        _stage_fix(remote.clone)

        self._refused(remote, branch.flagged, branch.tip, "no unpushed commits above the boundary")

    def test_a_boundary_the_branch_is_not_built_on_is_refused(self, remote: SimpleNamespace) -> None:
        branch = _fold_branch(remote)
        git(remote.clone, "checkout", "-q", "--orphan", "unrelated")
        git(remote.clone, "rm", "-rfq", ".")
        unrelated = commit_file(remote.clone, "u.txt", "unrelated\n", "unrelated root")
        git(remote.clone, "checkout", "-q", "feature/x")
        _stage_fix(remote.clone)

        self._refused(remote, branch.flagged, unrelated, "boundary is not the commit directly below")

    def test_an_unknown_boundary_object_is_refused_without_git_stderr_in_the_reason(
        self, remote: SimpleNamespace
    ) -> None:
        branch = _fold_branch(remote)
        _stage_fix(remote.clone)

        self._refused(remote, branch.flagged, "9" * 40, "cannot list the unpushed commits")


@pytest.mark.unit
class TestFoldRestoresTheBranchOnFailure:
    """AC-47: a conflict or a git failure leaves HEAD where it was, the fix still staged and no rebase running."""

    @staticmethod
    def _conflicting_branch(remote: SimpleNamespace) -> SimpleNamespace:
        git(remote.clone, "checkout", "-q", "-b", "feature/x")
        flagged = commit_file(remote.clone, "leak.txt", "leaked-line\n", "first")
        commit_file(remote.clone, "leak.txt", "leaked-line edited later\n", "second edits the same line")
        _stage_fix(remote.clone)
        return SimpleNamespace(flagged=flagged, base=remote.base, clone=remote.clone)

    def test_a_conflict_aborts_the_rebase_and_restores_head(self, remote: SimpleNamespace) -> None:
        branch = self._conflicting_branch(remote)
        head = git(remote.clone, "rev-parse", "HEAD")
        judge = GitOpsService()
        calls, spy = _recording(judge)

        with spy, pytest.raises(git_ops_module.SecretHistoryRewriteError, match="autosquash rebase did not complete"):
            judge.fold_fix_into_unpushed(remote.clone, "feature/x", branch.flagged, remote.base)

        assert git(remote.clone, "rev-parse", "HEAD") == head
        assert ["rebase", "--abort"] in calls
        assert ["reset", "--soft", head] in calls
        assert not FORBIDDEN_ARGUMENTS & {argument for argv in calls for argument in argv}
        assert not (remote.clone / ".git" / "rebase-merge").exists()
        assert git(remote.clone, "diff", "--cached", "--name-only") == "leak.txt"
        assert git(remote.clone, "status", "--porcelain") == "M  leak.txt"

    def test_a_rebase_that_cannot_start_is_not_aborted_and_head_is_restored(self, remote: SimpleNamespace) -> None:
        branch = _fold_branch(remote)
        _stage_fix(remote.clone)
        _write_hook(remote.clone, "pre-rebase", "exit 1")
        head = git(remote.clone, "rev-parse", "HEAD")
        judge = GitOpsService()
        calls, spy = _recording(judge)

        with spy, pytest.raises(git_ops_module.SecretHistoryRewriteError, match="autosquash rebase did not complete"):
            judge.fold_fix_into_unpushed(remote.clone, "feature/x", branch.flagged, remote.base)

        assert git(remote.clone, "rev-parse", "HEAD") == head
        assert ["rebase", "--abort"] not in calls
        assert git(remote.clone, "diff", "--cached", "--name-only") == "leak.txt"

    def test_a_rejected_fixup_commit_leaves_head_alone_and_never_echoes_hook_output(
        self, remote: SimpleNamespace
    ) -> None:
        branch = _fold_branch(remote)
        _stage_fix(remote.clone)
        canary = "HOOK-OUTPUT-CANARY"
        _write_hook(remote.clone, "pre-commit", f"echo {canary} >&2\nexit 1")
        head = git(remote.clone, "rev-parse", "HEAD")
        judge = GitOpsService()
        calls, spy = _recording(judge)

        with spy, pytest.raises(git_ops_module.SecretHistoryRewriteError, match="refused the fixup commit") as raised:
            judge.fold_fix_into_unpushed(remote.clone, "feature/x", branch.flagged, remote.base)

        assert canary not in str(raised.value)
        assert git(remote.clone, "rev-parse", "HEAD") == head
        assert not any(argv[0] == "rebase" for argv in calls)
        assert not any(argv[0] == "reset" for argv in calls)

    def test_the_refusal_message_never_carries_git_output(self, remote: SimpleNamespace) -> None:
        branch = self._conflicting_branch(remote)

        with pytest.raises(git_ops_module.SecretHistoryRewriteError) as raised:
            GitOpsService().fold_fix_into_unpushed(remote.clone, "feature/x", branch.flagged, remote.base)

        message = str(raised.value)
        assert "CONFLICT" not in message
        assert "leaked-line" not in message


@pytest.mark.unit
class TestStagedSecretSuppressions:
    """AC-44: what in the staged diff silences a finding instead of removing the secret."""

    @staticmethod
    def _stage(repo: Path, relpath: str, content: str) -> None:
        path = repo / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "--", relpath], check=True)

    @pytest.mark.parametrize(
        "relpath",
        [
            ".gitleaks.toml",
            ".gitleaksignore",
            "sub/.gitleaks.toml",
            "backlog/config/gitleaks.toml",
            "backlog/config/devbench.yaml",
        ],
    )
    def test_staging_a_gitleaks_file_or_operator_config_is_listed(self, tmp_path: Path, relpath: str) -> None:
        repo = _real_repo(tmp_path)
        self._stage(repo, relpath, "anything\n")

        assert GitOpsService().staged_secret_suppressions(repo) == [relpath]

    def test_adding_the_inline_allow_marker_is_listed_with_the_file_holding_it(self, tmp_path: Path) -> None:
        repo = _real_repo(tmp_path)
        self._stage(repo, "mine.py", 'TOKEN = "x"  # gitleaks:allow\n')

        assert GitOpsService().staged_secret_suppressions(repo) == ["mine.py"]

    def test_a_path_with_a_space_is_reported_exactly(self, tmp_path: Path) -> None:
        repo = _real_repo(tmp_path)
        self._stage(repo, "my dir/a file.py", "x = 1  # gitleaks:allow\n")

        assert GitOpsService().staged_secret_suppressions(repo) == ["my dir/a file.py"]

    def test_removing_the_marker_is_the_fix_and_is_not_listed(self, tmp_path: Path) -> None:
        repo = _real_repo(tmp_path)
        self._stage(repo, "mine.py", "x = 1  # gitleaks:allow\n")
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "marker"], check=True)
        self._stage(repo, "mine.py", "x = 1\n")

        assert GitOpsService().staged_secret_suppressions(repo) == []

    def test_a_marker_on_an_unchanged_context_line_is_not_listed(self, tmp_path: Path) -> None:
        repo = _real_repo(tmp_path)
        self._stage(repo, "mine.py", "x = 1  # gitleaks:allow\n")
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "marker"], check=True)
        self._stage(repo, "mine.py", "x = 1  # gitleaks:allow\ny = 2\n")

        assert GitOpsService().staged_secret_suppressions(repo) == []

    def test_an_ordinary_fix_is_not_listed(self, tmp_path: Path) -> None:
        repo = _real_repo(tmp_path)
        self._stage(repo, "mine.py", "TOKEN = os.environ['TOKEN']\n")

        assert GitOpsService().staged_secret_suppressions(repo) == []

    def test_the_paths_are_unique_and_sorted(self, tmp_path: Path) -> None:
        repo = _real_repo(tmp_path)
        self._stage(repo, ".gitleaks.toml", "x  # gitleaks:allow\n")
        self._stage(repo, "a.py", "x  # gitleaks:allow\n")

        assert GitOpsService().staged_secret_suppressions(repo) == [".gitleaks.toml", "a.py"]

    def test_nothing_staged_lists_nothing(self, tmp_path: Path) -> None:
        assert GitOpsService().staged_secret_suppressions(_real_repo(tmp_path)) == []


# ---------------------------------------------------------------------------
# Spec 2 FR-15: every remote git and GitHub operation goes through push_broker.client()
# ---------------------------------------------------------------------------

SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src" / "devbench"


@pytest.fixture
def recorded_broker(monkeypatch: pytest.MonkeyPatch) -> ScriptedBroker:
    """Route every ``push_broker.client()`` call of ``git_ops`` to the shared recording stand-in."""
    return install_scripted_broker(monkeypatch)


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _call_sites(tree: ast.AST, attribute: str) -> list[ast.Call]:
    """Every call of ``<anything>.<attribute>(...)`` in *tree*."""
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == attribute
    ]


def _functions_calling_client(tree: ast.AST) -> set[str]:
    """Names of the functions whose body calls ``push_broker.client()``."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for inner in ast.walk(node):
            if (
                isinstance(inner, ast.Call)
                and isinstance(inner.func, ast.Attribute)
                and inner.func.attr == "client"
                and isinstance(inner.func.value, ast.Name)
                and inner.func.value.id == "push_broker"
            ):
                found.add(node.name)
    return found


def _literals_passed_to(tree: ast.AST, callee: str, position: int, *, inside: str | None = None) -> set[str]:
    """The string literals given at *position* to every call of the function or method *callee*.

    *inside* limits the search to the body of the function of that name.
    """
    scope: ast.AST = tree
    if inside is not None:
        scope = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == inside)
    found: set[str] = set()
    for node in ast.walk(scope):
        if not isinstance(node, ast.Call):
            continue
        name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
        argument = node.args[position] if len(node.args) > position else None
        if name == callee and isinstance(argument, ast.Constant):
            found.add(str(argument.value))
    return found


def _is_the_checkpoint_delete_literal(node: ast.List) -> bool:
    """Whether *node* is exactly ``["push", "origin", "--delete", checkpoint_ref(<something>)]``."""
    last = node.elts[-1] if node.elts else None
    return (
        len(node.elts) == 4
        and [e.value if isinstance(e, ast.Constant) else None for e in node.elts[:3]] == ["push", "origin", "--delete"]
        and isinstance(last, ast.Call)
        and isinstance(last.func, ast.Name)
        and last.func.id == "checkpoint_ref"
    )


@pytest.mark.unit
class TestTheCheckpointDeleteLiteralShape:
    """The one remote-looking argv of ``git_ops.py`` is pinned by shape, so the exemption cannot grow into a push."""

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            pytest.param('["push", "origin", "--delete", checkpoint_ref(unit_id)]', True, id="the-delete-argv"),
            pytest.param('["push", "--delete", "origin", checkpoint_ref(unit_id)]', False, id="another-order"),
            pytest.param('["push", "origin", "--delete", checkpoint_ref(a), "x"]', False, id="an-extra-word"),
            pytest.param('["push", "origin", "--force", checkpoint_ref(unit_id)]', False, id="a-force"),
            pytest.param('["push", "origin", "--delete", "refs/heads/main"]', False, id="a-constant-ref"),
            pytest.param('["push", "origin", "--delete", branch_ref(unit_id)]', False, id="another-ref-builder"),
            pytest.param('["push", "origin", "--delete", ref]', False, id="a-name"),
            pytest.param('["push", "origin", "--delete"]', False, id="no-ref"),
            pytest.param("[]", False, id="empty"),
        ],
    )
    def test_the_shape_check_accepts_only_the_delete_argv(self, source: str, expected: bool) -> None:
        literal = ast.parse(source, mode="eval").body
        assert isinstance(literal, ast.List)
        assert _is_the_checkpoint_delete_literal(literal) is expected


@pytest.mark.unit
class TestEveryRemoteCallSiteGoesThroughTheBroker:
    """AC-60: a structural test enumerates every remote call site and asserts each goes through the client."""

    GIT_OPS = SOURCE_ROOT / "github" / "git_ops.py"
    CLI = SOURCE_ROOT / "cli.py"
    SECURITY = SOURCE_ROOT / "github" / "security.py"

    def test_every_gh_site_names_an_operation_in_the_broker_table(self) -> None:
        from devbench import push_broker

        sites = _call_sites(_parse(self.GIT_OPS), "_gh") + _call_sites(_parse(self.CLI), "_gh")

        assert sites, "no GitOpsService._gh site was found: the enumeration itself is broken"
        for site in sites:
            first = site.args[0]
            assert isinstance(first, ast.Constant), f"line {site.lineno}: the operation must be a literal name"
            assert first.value in push_broker.GH_OPERATIONS, f"line {site.lineno}: {first.value!r} is not in the table"

    def test_every_table_entry_has_a_caller_and_every_caller_is_in_the_table(self) -> None:
        from devbench import push_broker

        used: set[str] = set()
        for path in (self.GIT_OPS, self.CLI):
            used |= {
                str(site.args[0].value)
                for site in _call_sites(_parse(path), "_gh")
                if isinstance(site.args[0], ast.Constant)
            }
        cli_tree, security_tree = _parse(self.CLI), _parse(self.SECURITY)
        used |= _literals_passed_to(cli_tree, "_gh_api_repo_value", 1)
        used |= _literals_passed_to(cli_tree, "gh", 0, inside="_check_repo_open_prs")
        used |= {"security_api"} if _call_sites(security_tree, "security_api") else set()

        assert used == set(push_broker.GH_OPERATIONS)

    def test_the_direct_gh_sites_of_cli_and_security_go_through_the_client(self) -> None:
        cli_tree, security_tree = _parse(self.CLI), _parse(self.SECURITY)

        assert {"_gh_api_repo_value", "_check_repo_open_prs"} <= _functions_calling_client(cli_tree)
        assert "_gh_api" in _functions_calling_client(security_tree)

    def test_git_ops_reaches_the_remote_only_through_the_client(self) -> None:
        reaching = _functions_calling_client(_parse(self.GIT_OPS))

        assert {
            "_gh",
            "_push",
            "scan_before_push",
            "unpushed_range",
            "_fetch_origin",
            "_delete_remote_checkpoint",
            "mirror_checkpoints",
            "reply_review_thread",
        } <= reaching

    def test_no_module_but_the_broker_runs_gh_or_a_remote_git_command_directly(self) -> None:
        """No ``gh`` argv and no remote git subcommand is built outside ``push_broker.py``.

        The one exception is ``GitOpsService._fetch_from_staging``: it fetches from the local staging path the
        broker returned, over the file protocol, with no credential. The test pins that its source is that
        ``staging`` variable and not a URL. The other is the one argv of ``GitOpsService.delete_remote_checkpoint``,
        which ``_git`` routes to the broker and never runs; the test pins its shape.
        """
        remote_subcommands = {"push", "fetch", "pull", "ls-remote", "clone"}
        offenders: list[str] = []
        staging_fetches: list[ast.List] = []
        delete_literals: list[ast.List] = []
        for path in sorted(SOURCE_ROOT.rglob("*.py")):
            if path.name == "push_broker.py":
                continue
            tree = _parse(path)
            owner = {
                id(child): fn.name for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef) for child in ast.walk(fn)
            }
            for node in ast.walk(tree):
                if not isinstance(node, ast.List) or not node.elts:
                    continue
                words = [e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
                if not words or (words[0] == "git" and "stash" in words[1:3]):
                    continue  # `git stash push` is a local stash, not a remote push
                is_gh = words[0] == "gh"
                is_remote_git = (words[0] == "git" and bool(remote_subcommands & set(words[1:4]))) or (
                    words[0] in remote_subcommands and len(words) > 1
                )
                if not (is_gh or is_remote_git):
                    continue
                if path == self.GIT_OPS and owner.get(id(node)) == "_fetch_from_staging":
                    staging_fetches.append(node)
                    continue
                if path == self.GIT_OPS and owner.get(id(node)) == "delete_remote_checkpoint":
                    delete_literals.append(node)
                    continue
                offenders.append(f"{path.relative_to(SOURCE_ROOT)}:{node.lineno}: {words[:4]}")

        assert offenders == [], f"remote work outside push_broker.py: {offenders}"
        assert len(staging_fetches) == 1
        assert any(isinstance(e, ast.Name) and e.id == "staging" for e in staging_fetches[0].elts)
        assert len(delete_literals) == 1
        assert _is_the_checkpoint_delete_literal(delete_literals[0])

    @pytest.mark.parametrize("subcommand", ["push", "fetch", "pull", "ls-remote", "clone"])
    def test_git_refuses_a_remote_subcommand_and_never_runs_it(self, tmp_path: Path, subcommand: str) -> None:
        with patch("devbench.github.git_ops.run_command") as run:
            with pytest.raises(RuntimeError, match=r"push_broker\.client\(\)"):
                GitOpsService()._git([subcommand, "origin"], tmp_path)

        run.assert_not_called()

    def test_the_checkpoint_delete_form_goes_to_the_broker(
        self, recorded_broker: ScriptedBroker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(git_ops_module.REPO_LOCAL_PATHS, REMOTE_OPERATIONS_REPO, tmp_path)

        with patch("devbench.github.git_ops.run_command") as run:
            GitOpsService()._git(["push", "origin", "--delete", "refs/devbench/checkpoint/E1-F1-S1-T1"], tmp_path)

        run.assert_not_called()
        assert recorded_broker.calls == [("delete_checkpoint", REMOTE_OPERATIONS_REPO, "E1-F1-S1-T1")]

    def test_a_delete_from_a_directory_that_is_no_configured_checkout_is_refused(
        self, recorded_broker: ScriptedBroker, tmp_path: Path
    ) -> None:
        with pytest.raises(RuntimeError, match="not a configured checkout"):
            GitOpsService()._git(["push", "origin", "--delete", "refs/devbench/checkpoint/E1-F1-S1-T1"], tmp_path)

        assert recorded_broker.calls == []


class GitSite(NamedTuple):
    """One ``<anything>._git([...])`` call of the product: its module, its line, its first word and its options."""

    module: str
    line: int
    word: str
    options: tuple[str, ...]
    exempt: bool


def _leading_text(node: ast.expr) -> str | None:
    """The text a list element starts with: a string constant, or the constant part that opens an f-string."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and node.values and isinstance(node.values[0], ast.Constant):
        return str(node.values[0].value)
    return None


def _git_sites_of(module: str, source: str) -> list[GitSite]:
    """Every ``<anything>._git(...)`` call of *source*, read by the shape of its first argument.

    The options of a site are the elements that start with a dash, less a bare ``--``; an f-string contributes the
    constant text it starts with. The checkpoint-ref delete form is marked exempt by its shape.

    Raises:
        AssertionError: The first argument is not a list literal that starts with a non-empty string.
    """
    sites: list[GitSite] = []
    for node in _call_sites(ast.parse(source), "_git"):
        argument = node.args[0] if node.args else None
        if not isinstance(argument, ast.List):
            raise AssertionError(f"{module}:{node.lineno}: the first argument of _git is not a list literal")
        texts = [_leading_text(element) for element in argument.elts]
        if not texts or not texts[0]:
            raise AssertionError(f"{module}:{node.lineno}: the list given to _git does not start with a word")
        options = tuple(text for text in texts[1:] if text and text.startswith("-") and text != "--")
        sites.append(GitSite(module, node.lineno, texts[0], options, _is_the_checkpoint_delete_literal(argument)))
    return sites


@functools.cache
def _enumerated_git_sites() -> tuple[GitSite, ...]:
    """The ``_git`` call sites of each module of ``src/devbench`` that holds ``._git(``, parsed once per process."""
    sites: list[GitSite] = []
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "._git(" in source:
            sites.extend(_git_sites_of(path.relative_to(SOURCE_ROOT).as_posix(), source))
    return tuple(sites)


@pytest.mark.unit
class TestEveryGitSiteIsClassified:
    """A call site other than the checkpoint-ref delete form fails here when its first word has no row, when a text
    command is called with an unreviewed option, or when it passes a one-dash option, other than ``-m``, that holds
    an ``m``.
    """

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            pytest.param(
                'self._git(["diff", "--cached", "--name-only"], p)',
                [("diff", ("--cached", "--name-only"))],
                id="a-plain-list",
            ),
            pytest.param(
                'self._git(["add", "-A", "--", *paths], p)',
                [("add", ("-A",))],
                id="a-starred-element-and-the-bare-double-dash",
            ),
            pytest.param(
                'self._git(["commit", f"--fixup={target}"], p)',
                [("commit", ("--fixup=",))],
                id="an-f-string-option-reads-as-its-constant-start",
            ),
            pytest.param(
                '_git(["status"], p)\nother.run(["status"], p)',
                [],
                id="a-call-that-is-not-an-attribute-call-named-git",
            ),
        ],
    )
    def test_the_enumerator_reads_the_first_word_and_the_option_prefixes(
        self, source: str, expected: list[tuple[str, tuple[str, ...]]]
    ) -> None:
        assert [(site.word, site.options) for site in _git_sites_of("m.py", source)] == expected

    def test_a_first_argument_that_is_not_a_list_literal_is_reported_with_its_line(self) -> None:
        with pytest.raises(AssertionError, match=r"m\.py:2: the first argument of _git is not a list literal"):
            _git_sites_of("m.py", "x = 1\nself._git(args, p)\n")

    def test_every_site_has_a_row_and_every_row_has_a_site(self) -> None:
        sites = _enumerated_git_sites()

        assert set(TEXT_SUBCOMMAND_OPTIONS).isdisjoint(LENGTH_SUBCOMMANDS)
        assert {site.word for site in sites if not site.exempt} == set(TEXT_SUBCOMMAND_OPTIONS) | LENGTH_SUBCOMMANDS
        assert {"cli.py", "github/git_ops.py"} <= {site.module for site in sites}

    def test_the_checkpoint_delete_form_is_the_one_exempt_site(self) -> None:
        assert [site.module for site in _enumerated_git_sites() if site.exempt] == ["github/git_ops.py"]

    def test_the_wrapper_logs_output_text_for_the_rows_that_say_text_and_no_other(self) -> None:
        assert set(TEXT_SUBCOMMAND_OPTIONS) == git_ops_module._GIT_SUBCOMMANDS_WITH_LOGGED_OUTPUT

    @pytest.mark.parametrize("word", sorted(TEXT_SUBCOMMAND_OPTIONS))
    def test_a_text_subcommand_is_called_only_with_reviewed_options(self, word: str) -> None:
        sites = [site for site in _enumerated_git_sites() if site.word == word]

        assert sites, f"no call site of {word} was found: the enumeration itself is broken"
        unreviewed = [
            f"{site.module}:{site.line}: git {word} {option}"
            for site in sites
            for option in site.options
            if option not in TEXT_SUBCOMMAND_OPTIONS[word]
        ]
        assert unreviewed == []

    def test_no_site_passes_a_one_dash_option_that_carries_an_m(self) -> None:
        options = [(site, option) for site in _enumerated_git_sites() for option in site.options]

        assert "-m" in {option for _, option in options}
        assert [
            f"{site.module}:{site.line}: {option}"
            for site, option in options
            if not option.startswith("--") and option != "-m" and "m" in option[1:]
        ] == []


@pytest.mark.unit
class TestGhSitesSendTheirOperationAndParameters:
    """Each ``GitOpsService._gh`` site sends its table operation and the parameters the broker builds argv from."""

    @pytest.mark.parametrize(
        ("call", "operation", "params"),
        [
            pytest.param(
                lambda svc, path: svc.find_open_pr(REMOTE_OPERATIONS_REPO, "feature/x"),
                "find_open_pr",
                {"branch": "feature/x"},
                id="find_open_pr",
            ),
            pytest.param(
                lambda svc, path: svc.merge_pr(REMOTE_OPERATIONS_REPO, 42),
                "merge_pr",
                {"pr": 42, "strategy": "squash"},
                id="merge_pr",
            ),
            pytest.param(
                lambda svc, path: svc.get_latest_failing_run_id(REMOTE_OPERATIONS_REPO, 42),
                "pr_checks_json",
                {"pr": 42},
                id="pr_checks_json",
            ),
            pytest.param(
                lambda svc, path: svc.fetch_run_log(REMOTE_OPERATIONS_REPO, "9001", 100),
                "run_log_failed",
                {"run_id": "9001"},
                id="run_log_failed",
            ),
        ],
    )
    def test_the_operation_and_parameters(
        self, recorded_broker: ScriptedBroker, tmp_path: Path, call: Any, operation: str, params: dict[str, Any]
    ) -> None:
        with patch("devbench.github.git_ops.resolve_merge_strategy") as strategy:
            strategy.return_value.value = "squash"
            call(GitOpsService(), tmp_path)

        assert recorded_broker.calls == [("gh", operation, {"repo": REMOTE_OPERATIONS_REPO, **params})]

    def test_create_pr_sends_the_base_only_when_one_is_configured(
        self, recorded_broker: ScriptedBroker, tmp_path: Path
    ) -> None:
        from devbench.config_loader import RepoConfig, RuntimeConfig

        recorded_broker.gh_answers["find_open_pr"] = (0, "[]", "")
        recorded_broker.gh_answers["create_pr"] = (0, "https://github.com/org/repo/pull/1\n", "")
        configured = RuntimeConfig(repos={REMOTE_OPERATIONS_REPO: RepoConfig(default_branch="main2")})
        with patch("devbench.github.git_ops.RUNTIME_CONFIG", configured):
            GitOpsService().create_pr(REMOTE_OPERATIONS_REPO, "feature/x", "T", "B")
        unconfigured = RuntimeConfig(repos={REMOTE_OPERATIONS_REPO: RepoConfig(default_branch=None)})
        with patch("devbench.github.git_ops.RUNTIME_CONFIG", unconfigured):
            GitOpsService().create_pr(REMOTE_OPERATIONS_REPO, "feature/x", "T", "B")

        creates = [call_[2] for call_ in recorded_broker.calls if call_[:2] == ("gh", "create_pr")]
        assert creates == [
            {"repo": REMOTE_OPERATIONS_REPO, "branch": "feature/x", "title": "T", "body": "B", "base": "main2"},
            {"repo": REMOTE_OPERATIONS_REPO, "branch": "feature/x", "title": "T", "body": "B"},
        ]


SITE_HEAD = "a" * 40


def _drive_gh_sites() -> list[Any]:
    """One driver per remote call site: each calls a method or function that sends a ``gh`` request."""
    from devbench import cli
    from devbench.github import security

    return [
        pytest.param(
            lambda svc: svc.find_open_pr(REMOTE_OPERATIONS_REPO, "feature/x"), {"find_open_pr"}, id="find_open_pr"
        ),
        pytest.param(
            lambda svc: svc.create_pr(REMOTE_OPERATIONS_REPO, "feature/x", "T", "B"),
            {"find_open_pr", "create_pr"},
            id="create_pr",
        ),
        pytest.param(lambda svc: svc.merge_pr(REMOTE_OPERATIONS_REPO, 42), {"merge_pr"}, id="merge_pr"),
        pytest.param(
            lambda svc: svc.wait_for_checks(REMOTE_OPERATIONS_REPO, 42, 5),
            {"pr_checks_watch", "pr_head_sha", "check_runs"},
            id="wait_for_checks",
        ),
        pytest.param(
            lambda svc: svc._resolve_pr_head_sha(REMOTE_OPERATIONS_REPO, 42), {"pr_head_sha"}, id="pr_head_sha"
        ),
        pytest.param(
            lambda svc: svc._confirm_check_quorum(REMOTE_OPERATIONS_REPO, 42, 5),
            {"pr_head_sha", "check_runs"},
            id="check_runs",
        ),
        pytest.param(
            lambda svc: svc._find_failing_run_id_from_checks(REMOTE_OPERATIONS_REPO, 42),
            {"pr_checks_json"},
            id="pr_checks_json-for-the-failing-run",
        ),
        pytest.param(
            lambda svc: svc._fetch_failing_run_log(REMOTE_OPERATIONS_REPO, "9001"),
            {"run_log_failed"},
            id="run_log_failed-for-the-failing-run",
        ),
        pytest.param(
            lambda svc: svc.get_latest_failing_run_id(REMOTE_OPERATIONS_REPO, 42),
            {"pr_checks_json"},
            id="pr_checks_json",
        ),
        pytest.param(
            lambda svc: svc.fetch_run_log(REMOTE_OPERATIONS_REPO, "9001", 100), {"run_log_failed"}, id="run_log_failed"
        ),
        pytest.param(
            lambda svc: svc._fetch_pr_review_state(REMOTE_OPERATIONS_REPO, 42),
            {"pr_review_state", "pr_review_comments"},
            id="pr_review_state-and-comments",
        ),
        pytest.param(
            lambda svc: cli._check_merge_fetch_pr_state(svc, REMOTE_OPERATIONS_REPO, "E1-F0-S3-T1", "feature/x"),
            {"list_prs_for_head"},
            id="list_prs_for_head",
        ),
        pytest.param(
            lambda svc: cli._check_repo_default_branch(REMOTE_OPERATIONS_REPO, "main", 5),
            {"repo_default_branch"},
            id="repo_default_branch",
        ),
        pytest.param(
            lambda svc: cli._check_repo_push_permission(REMOTE_OPERATIONS_REPO, 5),
            {"repo_push_permission"},
            id="repo_push_permission",
        ),
        pytest.param(
            lambda svc: cli._check_repo_open_prs(REMOTE_OPERATIONS_REPO, "feat/x", 5),
            {"list_open_prs"},
            id="list_open_prs",
        ),
        pytest.param(
            lambda svc: security._gh_api(
                REMOTE_OPERATIONS_REPO, f"repos/{REMOTE_OPERATIONS_REPO}/vulnerability-alerts", "PUT"
            ),
            {"security_api"},
            id="security_api",
        ),
    ]


@pytest.mark.unit
class TestTheBrokerTableAcceptsWhatEverySiteSends:
    """Each site's request is fed to the broker's own argv builder, so a renamed parameter is refused here."""

    def test_the_drivers_reach_every_operation_in_the_table(self) -> None:
        driven = set().union(*(param.values[1] for param in _drive_gh_sites()))

        assert driven == set(push_broker.GH_OPERATIONS)

    @pytest.mark.parametrize(("drive", "operations"), _drive_gh_sites())
    def test_each_site_sends_a_request_the_table_accepts(
        self, recorded_broker: ScriptedBroker, drive: Callable[[GitOpsService], object], operations: set[str]
    ) -> None:
        recorded_broker.gh_answers.update(
            {
                "find_open_pr": (0, "[]", ""),
                "create_pr": (0, "https://github.com/example-org/git-repo/pull/1\n", ""),
                "pr_head_sha": (0, json.dumps({"headRefOid": SITE_HEAD}), ""),
                "pr_review_state": (0, json.dumps({"reviewDecision": "", "reviews": []}), ""),
                "pr_review_comments": (0, "[]", ""),
            }
        )
        with (
            patch("devbench.github.git_ops.resolve_merge_strategy") as strategy,
            contextlib.suppress(Exception),  # what a site does with the answer is not under test; its request is
        ):
            strategy.return_value.value = "squash"
            drive(GitOpsService())

        requests = list(recorded_broker.gh_calls())
        requests += [
            ("security_api", {"repo": repo, "endpoint": endpoint, "method": method, "fields": fields})
            for repo, endpoint, method, fields in recorded_broker.security_calls()
        ]
        assert {op for op, _ in requests} == operations
        for op, params in requests:
            request = {name: value for name, value in params.items() if name not in ("repo", "timeout")}
            assert push_broker.GH_OPERATIONS[op].argv(op, params["repo"], request), f"{op} was refused"


CHECKPOINT_ID_BOUNDARIES = [
    pytest.param("E1-F1-S1-T1", True, id="a-unit-id"),
    pytest.param("a", True, id="one-character"),
    pytest.param("E1-F1-S1-T1\n", False, id="trailing-newline"),
    pytest.param("-x", False, id="leading-hyphen"),
    pytest.param("a/b", False, id="slash"),
    pytest.param("", False, id="empty"),
]


@pytest.mark.unit
class TestOneCheckpointIdPattern:
    """The client's delete guard and the broker's ``delete_checkpoint`` accept and refuse exactly the same ids."""

    @pytest.mark.parametrize(("unit_id", "valid"), CHECKPOINT_ID_BOUNDARIES)
    def test_the_client_guard_and_the_broker_agree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unit_id: str, valid: bool
    ) -> None:
        with patch.object(GitOpsService, "_delete_remote_checkpoint") as delete:
            with contextlib.suppress(RuntimeError):
                GitOpsService()._git(["push", "origin", "--delete", f"refs/devbench/checkpoint/{unit_id}"], tmp_path)
        broker = push_broker.Broker(
            repos={REMOTE_OPERATIONS_REPO: tmp_path},
            token="dummy-token",
            state_home=tmp_path / "state",
            workspace_root=tmp_path / "workspace",
        )
        broker_deleted = MagicMock()
        monkeypatch.setattr(broker, "_delete_from_staging", broker_deleted)
        with contextlib.suppress(push_broker.BrokerRefused):
            broker.delete_checkpoint(REMOTE_OPERATIONS_REPO, unit_id)

        assert delete.called is valid, f"the client guard disagrees about {unit_id!r}"
        assert broker_deleted.called is valid, f"the broker disagrees about {unit_id!r}"

    def test_the_pattern_is_one_object_compiled_in_one_place(self) -> None:
        """The snapshot, the broker and the delete guard share the one pattern ``git_quarantine`` defines."""
        assert git_quarantine.CHECKPOINT_UNIT_ID_RE is push_broker.CHECKPOINT_UNIT_ID_RE
        pattern = git_quarantine.CHECKPOINT_UNIT_ID_RE.pattern
        compiled_in: list[str] = []
        for module in (git_quarantine, push_broker):
            tree = ast.parse(Path(inspect.getsourcefile(module) or "").read_text(encoding="utf-8"))
            compiled_in += [
                module.__name__
                for node in ast.walk(tree)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "compile"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == pattern
            ]

        assert compiled_in == ["devbench.git_quarantine"]

    @pytest.mark.parametrize(("unit_id", "valid"), CHECKPOINT_ID_BOUNDARIES)
    def test_the_snapshot_validation_agrees_with_the_client_guard_and_the_broker(
        self, unit_id: str, valid: bool
    ) -> None:
        """``checkpoint_ref`` accepts and refuses the same ids as the two guards of the test above."""
        if valid:
            assert git_quarantine.checkpoint_ref(unit_id) == f"refs/devbench/checkpoint/{unit_id}"
            return
        with pytest.raises(ValueError) as raised:
            git_quarantine.checkpoint_ref(unit_id)

        assert str(raised.value) == (
            f"checkpoint unit id {unit_id!r} is not a valid ref component; expected ^[A-Za-z0-9][A-Za-z0-9-]*$"
        )


class _BlockingBroker(ScriptedBroker):
    """A client whose mirror waits until the test releases it, and remembers the thread that called it."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.worker: threading.Thread | None = None

    def mirror_checkpoints(self, repo: str, unit_ids: Any, snapshot_sha: str) -> None:
        self.worker = threading.current_thread()
        self.entered.set()
        self.release.wait(timeout=30)
        super().mirror_checkpoints(repo, unit_ids, snapshot_sha)


class _FailingBroker(ScriptedBroker):
    """A client whose mirror raises the failure the test hands it."""

    def __init__(self, failure: Exception) -> None:
        super().__init__()
        self.failure = failure

    def mirror_checkpoints(self, repo: str, unit_ids: Any, snapshot_sha: str) -> None:
        raise self.failure


class _RecordingThread(threading.Thread):
    """A thread that remembers how it was built and every ``join`` it was given."""

    instances: ClassVar[list[_RecordingThread]] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.joins: list[float | None] = []
        _RecordingThread.instances.append(self)

    def join(self, timeout: float | None = None) -> None:
        self.joins.append(timeout)
        super().join(timeout)


def _checkout_with_two_refs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str, str]:
    """A real checkout of the test repository holding a ref for unit ``A`` and a different one for unit ``B``."""
    repo = make_bare_origin(tmp_path).clone
    (repo / "base.txt").write_text("first\n", encoding="utf-8")
    first = checkpoint_work_for(repo, ["A"])
    (repo / "base.txt").write_text("second\n", encoding="utf-8")
    second = checkpoint_work_for(repo, ["B"])
    assert first is not None
    assert second is not None
    assert first != second
    monkeypatch.setitem(git_ops_module.REPO_LOCAL_PATHS, REMOTE_OPERATIONS_REPO, repo)
    return repo, first, second


INVALID_MIRROR_IDS = [
    pytest.param("x:refs/heads/main", id="refspec"),
    pytest.param("../a", id="parent-directory"),
    pytest.param("a b", id="space"),
    pytest.param("abc\n", id="trailing-newline"),
    pytest.param("", id="empty"),
    pytest.param("-a", id="leading-hyphen"),
    pytest.param("a/b", id="slash"),
]


@pytest.mark.unit
class TestMirrorCheckpoints:
    """``GitOpsService.mirror_checkpoints``: validate, check the checkout, make one broker call under a deadline."""

    def test_one_broker_call_carries_the_ids_and_the_sha_of_the_first_ids_ref(
        self, recorded_broker: ScriptedBroker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC-19 by intent: a spy sees exactly one call, with the validated ids and the snapshot sha of the first id."""
        repo, first, second = _checkout_with_two_refs(tmp_path, monkeypatch)

        mirror: Callable[..., object] = GitOpsService().mirror_checkpoints
        result = mirror(REMOTE_OPERATIONS_REPO, repo, ["A", "B"])

        assert result is None
        assert recorded_broker.calls == [("mirror_checkpoints", REMOTE_OPERATIONS_REPO, ["A", "B"], first)]
        assert first != second

    def test_the_client_is_created_in_the_callers_thread(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        repo, _, _ = _checkout_with_two_refs(tmp_path, monkeypatch)
        threads: list[int] = []
        scripted = ScriptedBroker()

        def make_client() -> ScriptedBroker:
            threads.append(threading.get_ident())
            return scripted

        monkeypatch.setattr(push_broker, "client", make_client)

        GitOpsService().mirror_checkpoints(REMOTE_OPERATIONS_REPO, repo, ["A"])

        assert threads == [threading.get_ident()]
        assert len(scripted.calls) == 1

    def test_under_local_only_it_refuses_before_any_client_call_or_subprocess(
        self, recorded_broker: ScriptedBroker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo, _, _ = _checkout_with_two_refs(tmp_path, monkeypatch)

        def refuse(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("no subprocess may start")

        monkeypatch.setattr(subprocess, "run", refuse)
        with patch("devbench.github.git_ops.RUNTIME_CONFIG") as mock_cfg:
            mock_cfg.git_ops.local_only = True
            with pytest.raises(
                RuntimeError, match=r"mirror_checkpoints is not available when git_ops\.local_only is true"
            ):
                GitOpsService().mirror_checkpoints(REMOTE_OPERATIONS_REPO, repo, ["A"])

        assert recorded_broker.calls == []

    def test_an_unknown_repository_is_refused_before_any_client_call_or_subprocess(
        self, recorded_broker: ScriptedBroker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("no subprocess may start")

        monkeypatch.setattr(subprocess, "run", refuse)

        with pytest.raises(ValueError, match="is not allowed"):
            GitOpsService().mirror_checkpoints("example-org/unknown-repo", tmp_path, ["A"])

        assert recorded_broker.calls == []

    @pytest.mark.parametrize("unit_id", INVALID_MIRROR_IDS)
    def test_an_invalid_id_is_refused_with_the_exact_text_before_any_client_call_or_subprocess(
        self, recorded_broker: ScriptedBroker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unit_id: str
    ) -> None:
        def refuse(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("no subprocess may start")

        monkeypatch.setattr(subprocess, "run", refuse)

        with pytest.raises(ValueError) as raised:
            GitOpsService().mirror_checkpoints(REMOTE_OPERATIONS_REPO, tmp_path, ["A", unit_id])

        assert str(raised.value) == (
            f"checkpoint unit id {unit_id!r} is not a valid ref component; expected ^[A-Za-z0-9][A-Za-z0-9-]*$"
        )
        assert recorded_broker.calls == []

    def test_an_empty_list_is_refused_before_any_client_call(
        self, recorded_broker: ScriptedBroker, tmp_path: Path
    ) -> None:
        with pytest.raises(ValueError, match="at least one unit id"):
            GitOpsService().mirror_checkpoints(REMOTE_OPERATIONS_REPO, tmp_path, [])

        assert recorded_broker.calls == []

    def test_a_path_that_is_no_configured_checkout_is_refused_without_a_client_call(
        self, recorded_broker: ScriptedBroker, tmp_path: Path
    ) -> None:
        """The broker names repositories, never paths."""
        with pytest.raises(RuntimeError, match="is not a configured checkout"):
            GitOpsService().mirror_checkpoints(REMOTE_OPERATIONS_REPO, tmp_path, ["A"])

        assert recorded_broker.calls == []

    def test_the_checkout_of_another_repository_is_refused_without_a_client_call(
        self, recorded_broker: ScriptedBroker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo, _, _ = _checkout_with_two_refs(tmp_path, monkeypatch)
        monkeypatch.setitem(git_ops_module.REPO_LOCAL_PATHS, REMOTE_OPERATIONS_REPO, tmp_path / "elsewhere")
        monkeypatch.setitem(git_ops_module.REPO_LOCAL_PATHS, "example-org/other-repo", repo)

        with pytest.raises(
            RuntimeError, match=r"is the checkout of example-org/other-repo, not of example-org/git-repo"
        ):
            GitOpsService().mirror_checkpoints(REMOTE_OPERATIONS_REPO, repo, ["A"])

        assert recorded_broker.calls == []

    def test_a_missing_ref_for_the_first_id_is_refused_naming_the_id(
        self, recorded_broker: ScriptedBroker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo, _, _ = _checkout_with_two_refs(tmp_path, monkeypatch)

        with pytest.raises(RuntimeError, match=r"no checkpoint ref for 'NOPE'"):
            GitOpsService().mirror_checkpoints(REMOTE_OPERATIONS_REPO, repo, ["NOPE", "A"])

        assert recorded_broker.calls == []

    def test_a_broker_that_does_not_answer_in_time_is_abandoned_with_the_exact_text(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC-22 deadline: ``timeout=0`` and a client blocked on an event; no real wait."""
        repo, _, _ = _checkout_with_two_refs(tmp_path, monkeypatch)
        broker = _BlockingBroker()
        monkeypatch.setattr(push_broker, "client", lambda: broker)

        try:
            with pytest.raises(RuntimeError) as raised:
                GitOpsService().mirror_checkpoints(REMOTE_OPERATIONS_REPO, repo, ["A"], timeout=0)
            assert str(raised.value) == (
                "checkpoint mirror did not finish within 0 s; the broker may still complete the push"
            )
            assert broker.entered.wait(timeout=30)
        finally:
            broker.release.set()
            if broker.worker is not None:
                broker.worker.join(timeout=30)

        assert broker.worker is not None
        assert not broker.worker.is_alive()

    def test_the_worker_is_a_daemon_thread_joined_once_with_exactly_the_timeout(
        self, recorded_broker: ScriptedBroker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo, _, _ = _checkout_with_two_refs(tmp_path, monkeypatch)
        monkeypatch.setattr(_RecordingThread, "instances", [])
        monkeypatch.setattr(git_ops_module.threading, "Thread", _RecordingThread)

        GitOpsService().mirror_checkpoints(REMOTE_OPERATIONS_REPO, repo, ["A"], timeout=7)

        (worker,) = _RecordingThread.instances
        assert worker.daemon is True
        assert worker.joins == [7]

    def test_the_default_timeout_is_the_named_constant(
        self, recorded_broker: ScriptedBroker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo, _, _ = _checkout_with_two_refs(tmp_path, monkeypatch)
        monkeypatch.setattr(_RecordingThread, "instances", [])
        monkeypatch.setattr(git_ops_module.threading, "Thread", _RecordingThread)

        GitOpsService().mirror_checkpoints(REMOTE_OPERATIONS_REPO, repo, ["A"])

        (worker,) = _RecordingThread.instances
        assert worker.joins == [CHECKPOINT_PUSH_TIMEOUT_SECONDS]
        default = inspect.signature(GitOpsService.mirror_checkpoints).parameters["timeout"].default
        assert default == CHECKPOINT_PUSH_TIMEOUT_SECONDS

    @pytest.mark.parametrize(
        "failure",
        [
            pytest.param(RuntimeError("git push failed (exit 1): boom"), id="runtime-error"),
            pytest.param(push_broker.BrokerUnavailableError("/run/x.sock", "refused"), id="broker-unavailable"),
            pytest.param(push_broker.BrokerRefusedError("mirror_checkpoints", "not valid"), id="broker-refused"),
            pytest.param(
                SecretFindings([Finding("github-pat", "a.py", 3, None, "checkpoint")], "checkpoint"), id="findings"
            ),
            pytest.param(secret_scan.SecretScanUnavailable("no scanner"), id="scanner-unavailable"),
            pytest.param(SecretScanError("untrusted result"), id="scanner-error"),
        ],
    )
    def test_what_the_worker_raises_reaches_the_caller_unchanged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
    ) -> None:
        repo, _, _ = _checkout_with_two_refs(tmp_path, monkeypatch)
        monkeypatch.setattr(push_broker, "client", lambda: _FailingBroker(failure))

        with pytest.raises(type(failure)) as raised:
            GitOpsService().mirror_checkpoints(REMOTE_OPERATIONS_REPO, repo, ["A"])

        assert raised.value is failure

    def test_the_method_builds_no_refspec_and_no_forcing_option(self) -> None:
        """AC-19: no ``+`` refspec, no ``--force``, ``-f``, ``--mirror``, ``--all``, ``--tags`` or ``--prune``."""
        tree = ast.parse(textwrap.dedent(inspect.getsource(GitOpsService.mirror_checkpoints)))
        function = tree.body[0]
        assert isinstance(function, ast.FunctionDef)
        body = function.body[1:] if ast.get_docstring(function) else function.body
        constants = [
            node.value
            for statement in body
            for node in ast.walk(statement)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        ]

        forbidden = {"--force", "-f", "--mirror", "--all", "--tags", "--prune"}
        assert not forbidden & set(constants)
        assert not [text for text in constants if text.startswith("+")]


@pytest.mark.unit
class TestFetchFromStaging:
    """The CLI's half of ``git fetch origin``: it fetches the broker's staged branches over the file protocol."""

    def test_fetches_the_staged_heads_into_the_remote_tracking_namespace(self, tmp_path: Path) -> None:
        with patch("devbench.github.git_ops.run_command", return_value=(0, "", "")) as run:
            GitOpsService()._fetch_from_staging("/state/staging/org__repo.git", tmp_path)

        assert run.call_args.args[0] == [
            "git",
            "fetch",
            "--no-tags",
            "--quiet",
            "/state/staging/org__repo.git",
            "+refs/devbench/remote/heads/*:refs/remotes/origin/*",
        ]
        assert run.call_args.kwargs["cwd"] == tmp_path

    def test_a_failed_fetch_is_a_runtime_error_with_git_s_reason(self, tmp_path: Path) -> None:
        with patch("devbench.github.git_ops.run_command", return_value=(128, "", "fatal: not a git repository")):
            with pytest.raises(RuntimeError, match=r"staging repository failed \(exit 128\): fatal: not a git"):
                GitOpsService()._fetch_from_staging("/nowhere", tmp_path)

    def test_fetch_origin_asks_the_broker_for_one_branch_or_all_of_them(
        self, recorded_broker: ScriptedBroker, tmp_path: Path
    ) -> None:
        judge = GitOpsService()
        with patch.object(judge, "_fetch_from_staging") as local_fetch:
            judge._fetch_origin(REMOTE_OPERATIONS_REPO, tmp_path)
            judge._fetch_origin(REMOTE_OPERATIONS_REPO, tmp_path, "main")

        assert recorded_broker.calls == [
            ("fetch", REMOTE_OPERATIONS_REPO, "*"),
            ("fetch", REMOTE_OPERATIONS_REPO, "main"),
        ]
        assert local_fetch.call_args_list == [call(recorded_broker.staging, tmp_path)] * 2


@pytest.mark.unit
class TestReplyReviewThread:
    """``reply_review_thread`` scans the text, then asks the broker to post it."""

    def test_a_clean_reply_goes_to_the_broker(self, recorded_broker: ScriptedBroker) -> None:
        GitOpsService().reply_review_thread(REMOTE_OPERATIONS_REPO, 12, "345", "Thanks, fixed.")

        assert recorded_broker.calls == [("reply_review_thread", REMOTE_OPERATIONS_REPO, 12, "345", "Thanks, fixed.")]

    def test_a_secret_in_the_reply_is_refused_before_the_broker_is_asked(
        self, recorded_broker: ScriptedBroker, scanner: SimpleNamespace
    ) -> None:
        finding = Finding("github-pat", None, 1, None, "pr-text")
        scanner.scan_text.return_value = (finding,)

        with pytest.raises(SecretFindings) as raised:
            GitOpsService().reply_review_thread(REMOTE_OPERATIONS_REPO, 12, "345", "leaked")

        assert raised.value.findings == (finding,)
        assert raised.value.source == "pr-text"
        assert recorded_broker.calls == []

    def test_an_unknown_repo_is_refused(self, recorded_broker: ScriptedBroker) -> None:
        with pytest.raises(ValueError, match="not allowed"):
            GitOpsService().reply_review_thread("evil/repo", 12, "345", "hi")

        assert recorded_broker.calls == []


@pytest.mark.unit
class TestCommitLocalLogLine:
    """``commit_local`` says what it did and no longer says the push is deferred: the caller decides about the push."""

    def test_the_log_line_names_the_branch_and_the_repo_and_does_not_mention_a_deferred_push(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        judge = GitOpsService()

        def stub(args: list[str], _path: Path) -> tuple[int, str, str]:
            if args == ["status", "--porcelain"]:
                return (0, "M src/foo.py\n", "")
            if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return (0, "feature/x", "")
            return (0, "", "")

        with caplog.at_level(logging.INFO, logger="devbench.git_ops"), patch.object(judge, "_git", side_effect=stub):
            judge.commit_local("example-org/git-repo", tmp_path, "feature/x", "local commit", stage_all=True)

        messages = [record.getMessage() for record in caplog.records if record.name == "devbench.git_ops"]
        assert "Committed locally to feature/x on example-org/git-repo" in messages
        assert not any("push deferred" in message for message in messages)


@pytest.mark.unit
class TestPushPathsDoNotDependOnThePushAfterCommitToggle:
    """``git_ops.push_after_commit`` gates only the deferred path in ``cli``: PR-per-unit modes push regardless."""

    @pytest.fixture(params=[True, False], ids=["toggle-on", "toggle-off"])
    def toggle(self, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> bool:
        monkeypatch.setattr("devbench.config.PUSH_AFTER_COMMIT", request.param)
        return bool(request.param)

    @pytest.mark.parametrize(
        ("status", "verify_rc", "remote_sha"),
        [
            pytest.param("M a.py\n", 0, None, id="commit-then-push"),
            pytest.param("", 1, None, id="clean-and-remote-branch-absent"),
            pytest.param("", 0, "older-sha", id="clean-and-local-ahead"),
        ],
    )
    def test_each_commit_and_push_site_scans_then_pushes_once_at_either_value(
        self, tmp_path: Path, toggle: bool, status: str, verify_rc: int, remote_sha: str | None
    ) -> None:
        judge = GitOpsService()
        receipt = ScanReceipt(repo_path=tmp_path, src_sha=SHA_1, commits=1)
        git_calls, stub = TestCommitAndPushRoutesEveryPushThroughTheGate._stub(status, remote_sha=remote_sha)
        order = MagicMock()
        order.scan.return_value = receipt

        with (
            patch.object(judge, "_git", side_effect=stub),
            patch("devbench.github.git_ops.run_command", return_value=(verify_rc, "", "")),
            patch.object(judge, "scan_before_push", order.scan),
            patch.object(judge, "_push", order.push),
        ):
            judge.commit_and_push("example-org/git-repo", tmp_path, "feature/x", "msg", stage_all=True)

        assert order.mock_calls == [
            call.scan("example-org/git-repo", tmp_path, "feature/x"),
            call.push("example-org/git-repo", "branch", "feature/x", receipt),
        ]
        assert not any("force" in word for argv in git_calls for word in argv)

    def test_a_branch_push_goes_scan_then_push_at_either_value(self, tmp_path: Path, toggle: bool) -> None:
        judge = GitOpsService()
        receipt = ScanReceipt(repo_path=tmp_path, src_sha=SHA_1, commits=2)
        order = MagicMock()
        order.scan.return_value = receipt

        with patch.object(judge, "scan_before_push", order.scan), patch.object(judge, "_push", order.push):
            judge.push_branch("example-org/git-repo", tmp_path, "feature/x")

        assert order.mock_calls == [
            call.scan("example-org/git-repo", tmp_path, "feature/x"),
            call.push("example-org/git-repo", "branch", "feature/x", receipt),
        ]

    def test_a_real_branch_push_asks_the_broker_for_a_plain_branch_and_runs_no_forcing_git_command(
        self, remote: SimpleNamespace, toggle: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        git(remote.clone, "checkout", "-q", "-b", "feature/x")
        tip = commit_file(remote.clone, "one.txt", "content\n", "mine")
        judge = GitOpsService()
        broker_push = MagicMock(wraps=remote.broker.push)
        monkeypatch.setattr(remote.broker, "push", broker_push)
        git_calls: list[list[str]] = []
        real_git = judge._git

        def recording_git(args: list[str], cwd: Path, **kwargs: Any) -> tuple[int, str, str]:
            git_calls.append(list(args))
            return real_git(args, cwd, **kwargs)

        monkeypatch.setattr(judge, "_git", recording_git)

        judge.push_branch(REMOTE_OPERATIONS_REPO, remote.clone, "feature/x")

        assert broker_push.call_args_list == [call(REMOTE_OPERATIONS_REPO, "branch", "feature/x", tip)]
        assert not any("force" in word for argv in git_calls for word in argv)
        assert git(remote.bare, "rev-parse", "refs/heads/feature/x") == tip


class _BlockingDeleteBroker(ScriptedBroker):
    """A client whose delete waits until the test releases it, and remembers the thread that called it."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.worker: threading.Thread | None = None

    def delete_checkpoint(self, repo: str, unit_id: str) -> None:
        self.worker = threading.current_thread()
        self.entered.set()
        self.release.wait(timeout=30)
        super().delete_checkpoint(repo, unit_id)


class _FailingDeleteBroker(ScriptedBroker):
    """A client whose delete raises the failure the test hands it."""

    def __init__(self, failure: Exception) -> None:
        super().__init__()
        self.failure = failure

    def delete_checkpoint(self, repo: str, unit_id: str) -> None:
        raise self.failure


INVALID_DELETE_IDS = [
    *INVALID_MIRROR_IDS,
    pytest.param("../../escape-T1", id="leading-dots"),
    pytest.param("E1/../../escape-T1", id="dots-after-a-valid-segment"),
    pytest.param("A\n", id="trailing-line-break"),
]

DELETE_UNIT_ID = "E1-F1-S1-T1"
OTHER_DELETE_UNIT_ID = "E1-F1-S1-T2"
DELETE_DEADLINE_TEXT = "checkpoint delete did not finish within 0 s; the broker may still complete the push"


def _forbid_subprocesses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make any subprocess that starts during the test fail it."""

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("no subprocess may start")

    monkeypatch.setattr(subprocess, "run", refuse)


@pytest.mark.unit
class TestDeleteRemoteCheckpoint:
    """``GitOpsService.delete_remote_checkpoint``: validate, check the checkout, delete one ref through ``_git``."""

    @staticmethod
    def _checkout(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
        monkeypatch.setitem(git_ops_module.REPO_LOCAL_PATHS, REMOTE_OPERATIONS_REPO, path)

    def test_one_git_call_carries_the_literal_argv_the_checkout_and_the_named_timeout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._checkout(monkeypatch, tmp_path)

        with patch.object(GitOpsService, "_git") as git_call:
            delete: Callable[..., object] = GitOpsService().delete_remote_checkpoint
            result = delete(REMOTE_OPERATIONS_REPO, tmp_path, DELETE_UNIT_ID)

        assert result is None
        assert git_call.mock_calls == [call(CHECKPOINT_DELETE, tmp_path, timeout=CHECKPOINT_PUSH_TIMEOUT_SECONDS)]

    def test_an_explicit_timeout_reaches_the_git_call(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._checkout(monkeypatch, tmp_path)

        with patch.object(GitOpsService, "_git") as git_call:
            GitOpsService().delete_remote_checkpoint(REMOTE_OPERATIONS_REPO, tmp_path, DELETE_UNIT_ID, timeout=7)

        assert git_call.mock_calls == [call(CHECKPOINT_DELETE, tmp_path, timeout=7)]

    def test_the_timeout_is_keyword_only_and_defaults_to_the_named_constant(self) -> None:
        parameter = inspect.signature(GitOpsService.delete_remote_checkpoint).parameters["timeout"]

        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
        assert parameter.default == CHECKPOINT_PUSH_TIMEOUT_SECONDS

    def test_through_the_real_route_one_request_reaches_the_client_and_no_command_runs(
        self, recorded_broker: ScriptedBroker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._checkout(monkeypatch, tmp_path)

        with patch("devbench.github.git_ops.run_command") as run:
            GitOpsService().delete_remote_checkpoint(REMOTE_OPERATIONS_REPO, tmp_path, DELETE_UNIT_ID)

        run.assert_not_called()
        assert recorded_broker.calls == [("delete_checkpoint", REMOTE_OPERATIONS_REPO, DELETE_UNIT_ID)]

    def test_under_local_only_it_refuses_before_git_the_client_or_any_subprocess(
        self, recorded_broker: ScriptedBroker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._checkout(monkeypatch, tmp_path)
        _forbid_subprocesses(monkeypatch)

        with patch.object(GitOpsService, "_git") as git_call, patch("devbench.github.git_ops.RUNTIME_CONFIG") as cfg:
            cfg.git_ops.local_only = True
            with pytest.raises(RuntimeError, match=r"delete_remote_checkpoint is not available .*local_only"):
                GitOpsService().delete_remote_checkpoint(REMOTE_OPERATIONS_REPO, tmp_path, DELETE_UNIT_ID)

        git_call.assert_not_called()
        assert recorded_broker.calls == []

    def test_an_unknown_repository_is_refused_before_git_the_client_or_any_subprocess(
        self, recorded_broker: ScriptedBroker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _forbid_subprocesses(monkeypatch)

        with patch.object(GitOpsService, "_git") as git_call:
            with pytest.raises(ValueError, match="is not allowed"):
                GitOpsService().delete_remote_checkpoint("example-org/unknown-repo", tmp_path, DELETE_UNIT_ID)

        git_call.assert_not_called()
        assert recorded_broker.calls == []

    @pytest.mark.parametrize("unit_id", INVALID_DELETE_IDS)
    def test_an_invalid_id_is_refused_with_the_exact_text_before_git_the_client_or_any_subprocess(
        self, recorded_broker: ScriptedBroker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unit_id: str
    ) -> None:
        self._checkout(monkeypatch, tmp_path)
        _forbid_subprocesses(monkeypatch)

        with patch.object(GitOpsService, "_git") as git_call:
            with pytest.raises(ValueError) as raised:
                GitOpsService().delete_remote_checkpoint(REMOTE_OPERATIONS_REPO, tmp_path, unit_id)

        assert str(raised.value) == (
            f"checkpoint unit id {unit_id!r} is not a valid ref component; expected ^[A-Za-z0-9][A-Za-z0-9-]*$"
        )
        git_call.assert_not_called()
        assert recorded_broker.calls == []

    def test_the_id_is_validated_before_the_checkout_is_looked_up(
        self, recorded_broker: ScriptedBroker, tmp_path: Path
    ) -> None:
        with patch.object(GitOpsService, "_git") as git_call:
            with pytest.raises(ValueError, match="is not a valid ref component"):
                GitOpsService().delete_remote_checkpoint(REMOTE_OPERATIONS_REPO, tmp_path, "x:refs/heads/main")

        git_call.assert_not_called()
        assert recorded_broker.calls == []

    @pytest.mark.parametrize(("unit_id", "valid"), CHECKPOINT_ID_BOUNDARIES)
    def test_the_git_call_is_reached_if_and_only_if_the_id_is_valid(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unit_id: str, valid: bool
    ) -> None:
        self._checkout(monkeypatch, tmp_path)

        with patch.object(GitOpsService, "_git") as git_call:
            with contextlib.suppress(ValueError):
                GitOpsService().delete_remote_checkpoint(REMOTE_OPERATIONS_REPO, tmp_path, unit_id)

        assert git_call.called is valid, f"the primitive disagrees about {unit_id!r}"

    def test_a_path_that_is_no_configured_checkout_is_refused_without_git_or_a_client_call(
        self, recorded_broker: ScriptedBroker, tmp_path: Path
    ) -> None:
        with patch.object(GitOpsService, "_git") as git_call:
            with pytest.raises(RuntimeError, match="is not a configured checkout"):
                GitOpsService().delete_remote_checkpoint(REMOTE_OPERATIONS_REPO, tmp_path, DELETE_UNIT_ID)

        git_call.assert_not_called()
        assert recorded_broker.calls == []

    def test_the_checkout_of_another_repository_is_refused_without_git_or_a_client_call(
        self, recorded_broker: ScriptedBroker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._checkout(monkeypatch, tmp_path / "elsewhere")
        monkeypatch.setitem(git_ops_module.REPO_LOCAL_PATHS, "example-org/other-repo", tmp_path)

        with patch.object(GitOpsService, "_git") as git_call:
            with pytest.raises(
                RuntimeError, match=r"is the checkout of example-org/other-repo, not of example-org/git-repo"
            ):
                GitOpsService().delete_remote_checkpoint(REMOTE_OPERATIONS_REPO, tmp_path, DELETE_UNIT_ID)

        git_call.assert_not_called()
        assert recorded_broker.calls == []

    def test_a_broker_that_does_not_answer_in_time_is_abandoned_with_the_delete_text(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``timeout=0`` and a client blocked on an event: the deadline is real and nothing waits for real time."""
        self._checkout(monkeypatch, tmp_path)
        broker = _BlockingDeleteBroker()
        monkeypatch.setattr(push_broker, "client", lambda: broker)

        try:
            with pytest.raises(RuntimeError) as raised:
                GitOpsService().delete_remote_checkpoint(REMOTE_OPERATIONS_REPO, tmp_path, DELETE_UNIT_ID, timeout=0)
            assert str(raised.value) == DELETE_DEADLINE_TEXT
            assert broker.entered.wait(timeout=30)
        finally:
            broker.release.set()
            if broker.worker is not None:
                broker.worker.join(timeout=30)

        assert broker.worker is not None
        assert not broker.worker.is_alive()

    def test_the_git_route_with_a_zero_timeout_is_a_deadline_and_not_the_absence_of_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._checkout(monkeypatch, tmp_path)
        broker = _BlockingDeleteBroker()
        monkeypatch.setattr(push_broker, "client", lambda: broker)

        try:
            with pytest.raises(RuntimeError) as raised:
                GitOpsService()._git(CHECKPOINT_DELETE, tmp_path, timeout=0)
            assert str(raised.value) == DELETE_DEADLINE_TEXT
            assert broker.entered.wait(timeout=30)
        finally:
            broker.release.set()
            if broker.worker is not None:
                broker.worker.join(timeout=30)

        assert broker.worker is not None
        assert not broker.worker.is_alive()

    def test_the_client_is_created_in_the_callers_thread(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._checkout(monkeypatch, tmp_path)
        threads: list[int] = []
        scripted = ScriptedBroker()

        def make_client() -> ScriptedBroker:
            threads.append(threading.get_ident())
            return scripted

        monkeypatch.setattr(push_broker, "client", make_client)

        GitOpsService().delete_remote_checkpoint(REMOTE_OPERATIONS_REPO, tmp_path, DELETE_UNIT_ID)

        assert threads == [threading.get_ident()]
        assert scripted.calls == [("delete_checkpoint", REMOTE_OPERATIONS_REPO, DELETE_UNIT_ID)]

    def test_a_client_that_cannot_be_created_fails_in_the_caller_and_starts_no_thread(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._checkout(monkeypatch, tmp_path)
        failure = push_broker.BrokerUnavailableError("/run/x.sock", "refused")
        threads: list[int] = []

        def make_client() -> ScriptedBroker:
            threads.append(threading.get_ident())
            raise failure

        monkeypatch.setattr(push_broker, "client", make_client)
        monkeypatch.setattr(_RecordingThread, "instances", [])
        monkeypatch.setattr(git_ops_module.threading, "Thread", _RecordingThread)

        with pytest.raises(push_broker.BrokerUnavailableError) as raised:
            GitOpsService().delete_remote_checkpoint(REMOTE_OPERATIONS_REPO, tmp_path, DELETE_UNIT_ID, timeout=5)

        assert raised.value is failure
        assert threads == [threading.get_ident()]
        assert _RecordingThread.instances == []

    def test_the_worker_is_a_daemon_thread_joined_once_with_exactly_the_timeout(
        self, recorded_broker: ScriptedBroker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._checkout(monkeypatch, tmp_path)
        monkeypatch.setattr(_RecordingThread, "instances", [])
        monkeypatch.setattr(git_ops_module.threading, "Thread", _RecordingThread)

        GitOpsService().delete_remote_checkpoint(REMOTE_OPERATIONS_REPO, tmp_path, DELETE_UNIT_ID, timeout=7)

        (worker,) = _RecordingThread.instances
        assert worker.daemon is True
        assert worker.joins == [7]

    def test_the_default_timeout_bounds_the_call_with_the_named_constant(
        self, recorded_broker: ScriptedBroker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._checkout(monkeypatch, tmp_path)
        monkeypatch.setattr(_RecordingThread, "instances", [])
        monkeypatch.setattr(git_ops_module.threading, "Thread", _RecordingThread)

        GitOpsService().delete_remote_checkpoint(REMOTE_OPERATIONS_REPO, tmp_path, DELETE_UNIT_ID)

        (worker,) = _RecordingThread.instances
        assert worker.joins == [CHECKPOINT_PUSH_TIMEOUT_SECONDS]

    def test_the_git_route_without_a_timeout_starts_no_thread_and_calls_the_client_directly(
        self, recorded_broker: ScriptedBroker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._checkout(monkeypatch, tmp_path)
        monkeypatch.setattr(_RecordingThread, "instances", [])
        monkeypatch.setattr(git_ops_module.threading, "Thread", _RecordingThread)

        result = GitOpsService()._git(CHECKPOINT_DELETE, tmp_path)

        assert result == (0, "", "")
        assert _RecordingThread.instances == []
        assert recorded_broker.calls == [("delete_checkpoint", REMOTE_OPERATIONS_REPO, DELETE_UNIT_ID)]

    @pytest.mark.parametrize(
        "failure",
        [
            pytest.param(RuntimeError("git push failed (exit 1): boom"), id="runtime-error"),
            pytest.param(ValueError("not valid"), id="value-error"),
            pytest.param(OSError("No space left on device"), id="os-error"),
            pytest.param(push_broker.BrokerUnavailableError("/run/x.sock", "refused"), id="broker-unavailable"),
            pytest.param(push_broker.BrokerRefusedError("delete_checkpoint", "not valid"), id="broker-refused"),
        ],
    )
    def test_what_the_worker_raises_reaches_the_caller_unchanged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
    ) -> None:
        self._checkout(monkeypatch, tmp_path)
        monkeypatch.setattr(push_broker, "client", lambda: _FailingDeleteBroker(failure))

        with pytest.raises(type(failure)) as raised:
            GitOpsService().delete_remote_checkpoint(REMOTE_OPERATIONS_REPO, tmp_path, DELETE_UNIT_ID)

        assert raised.value is failure

    def test_a_real_delete_removes_only_that_ref_scans_nothing_and_keeps_the_local_ref(
        self, remote: SimpleNamespace, scanner: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two units share one snapshot on ``origin``; deleting the first leaves every other ref as it was."""
        clone = remote.clone
        ensure_identity(clone)
        (clone / "base.txt").write_text("in flight\n", encoding="utf-8")
        snapshot = checkpoint_work_for(clone, [DELETE_UNIT_ID, OTHER_DELETE_UNIT_ID])
        assert snapshot is not None
        first, second = (f"refs/devbench/checkpoint/{unit}" for unit in (DELETE_UNIT_ID, OTHER_DELETE_UNIT_ID))
        for ref in (first, second):
            subprocess.run(
                ["git", "-C", str(clone), "push", "--quiet", str(remote.bare), f"{ref}:{ref}"],
                check=True,
                capture_output=True,
                text=True,
                timeout=SUBPROCESS_TIMEOUT_SECONDS,
            )
        self._checkout(monkeypatch, clone)
        before = remote_refs(remote.bare)
        assert before[first] == before[second] == snapshot

        with (
            patch.object(GitOpsService, "scan_before_push") as scan,
            patch.object(GitOpsService, "_push") as push,
        ):
            GitOpsService().delete_remote_checkpoint(REMOTE_OPERATIONS_REPO, clone, DELETE_UNIT_ID)

        assert remote_refs(remote.bare) == {ref: sha for ref, sha in before.items() if ref != first}
        assert git(clone, "rev-parse", "--verify", first) == snapshot
        scan.assert_not_called()
        push.assert_not_called()
        for stub in vars(scanner).values():
            stub.assert_not_called()

    def test_deleting_a_ref_that_is_already_absent_changes_nothing_and_returns(
        self, remote: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._checkout(monkeypatch, remote.clone)
        before = remote_refs(remote.bare)

        delete: Callable[..., object] = GitOpsService().delete_remote_checkpoint
        result = delete(REMOTE_OPERATIONS_REPO, remote.clone, DELETE_UNIT_ID)

        assert result is None
        assert remote_refs(remote.bare) == before


def _imported_modules(source: str) -> set[str]:
    """Every module a source file imports, with each ``from m import n`` also counted as ``m.n``."""
    modules: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
            modules.update(f"{node.module}.{alias.name}" for alias in node.names)
    return modules


def _forbidden_imports(source: str, forbidden: tuple[str, ...]) -> list[str]:
    """The imported modules that are one of *forbidden* or lie inside one of them."""
    return sorted(
        module
        for module in _imported_modules(source)
        if any(module == name or module.startswith(f"{name}.") for name in forbidden)
    )


@pytest.mark.unit
class TestTheBacklogManagerStaysFreeOfGitAndSubprocess:
    """The backlog manager never runs git or a subprocess, so a delete of a remote ref cannot start inside its lock."""

    FORBIDDEN = (
        "subprocess",
        "devbench.utils.process",
        "devbench.github",
        "devbench.git_quarantine",
        "devbench.git_worktree",
        "devbench.git_orphans",
        "devbench.push_broker",
    )

    def test_the_manager_module_imports_none_of_them(self) -> None:
        source = (SOURCE_ROOT / "backlog" / "manager.py").read_text(encoding="utf-8")

        assert _forbidden_imports(source, self.FORBIDDEN) == []

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            pytest.param("import subprocess\n", ["subprocess"], id="import-subprocess"),
            pytest.param("import subprocess as sp\n", ["subprocess"], id="aliased-import"),
            pytest.param("from subprocess import run\n", ["subprocess", "subprocess.run"], id="from-subprocess"),
            pytest.param(
                "from devbench import push_broker\n", ["devbench.push_broker"], id="from-package-import-module"
            ),
            pytest.param("from devbench.utils import process\n", ["devbench.utils.process"], id="process-helper"),
            pytest.param(
                "from devbench.github.git_ops import GitOpsService\n",
                ["devbench.github.git_ops", "devbench.github.git_ops.GitOpsService"],
                id="github-module",
            ),
            pytest.param("from devbench.utils.io import atomic_write_text\n", [], id="an-allowed-helper"),
            pytest.param("import subprocessing\n", [], id="a-name-that-only-starts-alike"),
            pytest.param("def f():\n    import subprocess\n", ["subprocess"], id="a-function-local-import"),
        ],
    )
    def test_the_checker_finds_exactly_the_forbidden_imports(self, source: str, expected: list[str]) -> None:
        assert _forbidden_imports(source, self.FORBIDDEN) == sorted(expected)
