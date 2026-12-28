"""The code state of a repository: the tree of what is staged and the tree of the whole working tree."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest
from test_integration.conftest import git

from devbench.verification import state
from devbench.verification.state import CodeState, CodeStateError, compute_code_state


def head_tree(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD^{tree}")


def git_with_input(repo: Path, args: list[str], text: str) -> str:
    completed = subprocess.run(["git", "-C", str(repo), *args], input=text, capture_output=True, text=True, check=True)
    return completed.stdout.strip()


def state_of(repo: Path, *, owned: list[str] | None = None, declared: list[str] | None = None) -> CodeState:
    return compute_code_state(repo, state.build_exclude_pathspecs(owned or [], declared or []))


def test_a_repository_without_an_index_file_has_an_empty_staged_tree(tmp_path: Path) -> None:
    repo = tmp_path / "fresh"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "notes.txt").write_text("not tracked\n", encoding="utf-8")
    index = repo / ".git" / "index"
    assert not index.exists()

    result = compute_code_state(repo, [])

    empty_tree = git_with_input(repo, ["mktree"], "")
    assert result.staged_tree == empty_tree
    assert result.worktree_tree != empty_tree
    assert not index.exists()


def test_owned_paths_are_listed_only_when_inside_the_toplevel(tmp_path: Path) -> None:
    top = tmp_path / "top"
    workspace = top / "workspace"
    inside = state.devbench_owned_paths(
        toplevel=top,
        workspace_root=workspace,
        backlog_root=workspace / "backlog",
        backlog_index=workspace / "BACKLOG.md",
        log_file=workspace / "logs" / "orchestrator.log",
    )
    assert inside == [
        "workspace/.devbench",
        "workspace/.devbench-worktrees",
        "workspace/hook-logs.jsonl",
        "workspace/logs/orchestrator.log",
        "workspace/BACKLOG.md",
        "workspace/backlog",
    ]

    elsewhere = tmp_path / "elsewhere"
    outside = state.devbench_owned_paths(
        toplevel=top,
        workspace_root=elsewhere,
        backlog_root=elsewhere / "backlog",
        backlog_index=elsewhere / "BACKLOG.md",
        log_file=top / "run.log",
    )
    assert outside == ["run.log"]


def test_an_owned_path_that_is_the_toplevel_itself_is_not_listed(tmp_path: Path) -> None:
    assert state.devbench_owned_paths(
        toplevel=tmp_path,
        workspace_root=tmp_path / "workspace",
        backlog_root=tmp_path,
        backlog_index=tmp_path / "workspace" / "BACKLOG.md",
        log_file=tmp_path / "workspace" / "run.log",
    ) == [
        "workspace/.devbench",
        "workspace/.devbench-worktrees",
        "workspace/hook-logs.jsonl",
        "workspace/run.log",
        "workspace/BACKLOG.md",
    ]


def test_a_symlinked_owned_path_is_listed_by_its_own_name(tmp_path: Path) -> None:
    top = tmp_path / "top"
    top.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (top / ".devbench").symlink_to(elsewhere, target_is_directory=True)

    owned = state.devbench_owned_paths(
        toplevel=top,
        workspace_root=top,
        backlog_root=top / "backlog",
        backlog_index=top / "BACKLOG.md",
        log_file=top / "run.log",
    )

    assert ".devbench" in owned


def test_clean_tree_states_equal_the_head_tree(tmp_repo_dir: Path) -> None:
    assert state_of(tmp_repo_dir) == CodeState(head_tree(tmp_repo_dir), head_tree(tmp_repo_dir))


def test_a_staged_change_changes_both_trees(tmp_repo_dir: Path) -> None:
    (tmp_repo_dir / "README.md").write_text("# Changed\n", encoding="utf-8")
    git(tmp_repo_dir, "add", "README.md")

    now = state_of(tmp_repo_dir)

    assert now.staged_tree != head_tree(tmp_repo_dir)
    assert now.worktree_tree == now.staged_tree


def test_an_unstaged_edit_changes_only_the_worktree_tree(tmp_repo_dir: Path) -> None:
    (tmp_repo_dir / "README.md").write_text("# Edited\n", encoding="utf-8")

    now = state_of(tmp_repo_dir)

    assert now.staged_tree == head_tree(tmp_repo_dir)
    assert now.worktree_tree != head_tree(tmp_repo_dir)


def test_an_untracked_file_changes_the_worktree_tree(tmp_repo_dir: Path) -> None:
    (tmp_repo_dir / "new.txt").write_text("new\n", encoding="utf-8")

    now = state_of(tmp_repo_dir)

    assert now.staged_tree == head_tree(tmp_repo_dir)
    assert now.worktree_tree != head_tree(tmp_repo_dir)


def test_an_ignored_file_changes_nothing(tmp_repo_dir: Path) -> None:
    exclude_file = tmp_repo_dir / ".git" / "info" / "exclude"
    exclude_file.write_text(exclude_file.read_text(encoding="utf-8") + "ignored.txt\n", encoding="utf-8")
    before = state_of(tmp_repo_dir)

    (tmp_repo_dir / "ignored.txt").write_text("ignored\n", encoding="utf-8")

    assert state_of(tmp_repo_dir) == before


def test_a_mode_change_changes_the_state(tmp_repo_dir: Path) -> None:
    before = state_of(tmp_repo_dir)
    readme = tmp_repo_dir / "README.md"
    readme.chmod(readme.stat().st_mode | stat.S_IXUSR)

    now = state_of(tmp_repo_dir)

    assert now.staged_tree == before.staged_tree
    assert now.worktree_tree != before.worktree_tree


def test_the_real_index_bytes_are_unchanged(tmp_repo_dir: Path) -> None:
    (tmp_repo_dir / "README.md").write_text("# Staged\n", encoding="utf-8")
    git(tmp_repo_dir, "add", "README.md")
    (tmp_repo_dir / "untracked.txt").write_text("untracked\n", encoding="utf-8")
    index = tmp_repo_dir / ".git" / "index"
    bytes_before = index.read_bytes()
    status_before = git(tmp_repo_dir, "status", "--porcelain")

    state_of(tmp_repo_dir)

    assert index.read_bytes() == bytes_before
    assert git(tmp_repo_dir, "status", "--porcelain") == status_before


def test_the_process_environment_is_unchanged(tmp_repo_dir: Path) -> None:
    before = dict(os.environ)

    state_of(tmp_repo_dir)

    assert dict(os.environ) == before


def test_the_worktree_tree_equals_the_tree_a_commit_of_everything_would_have(tmp_repo_dir: Path) -> None:
    (tmp_repo_dir / "README.md").write_text("# Edited\n", encoding="utf-8")
    (tmp_repo_dir / "new.txt").write_text("new\n", encoding="utf-8")
    now = state_of(tmp_repo_dir)

    git(tmp_repo_dir, "add", "-A")

    assert git(tmp_repo_dir, "write-tree") == now.worktree_tree


def test_devbench_owned_paths_do_not_change_the_state(tmp_repo_dir: Path) -> None:
    workspace = tmp_repo_dir
    (workspace / "BACKLOG.md").write_text("# Backlog\n", encoding="utf-8")
    git(workspace, "add", "BACKLOG.md")
    owned = state.devbench_owned_paths(
        toplevel=workspace,
        workspace_root=workspace,
        backlog_root=workspace / "backlog",
        backlog_index=workspace / "BACKLOG.md",
        log_file=workspace / "logs" / "orchestrator.log",
    )
    before = state_of(workspace, owned=owned)

    (workspace / "BACKLOG.md").write_text("# Backlog\n\nedited\n", encoding="utf-8")
    for name in (
        "backlog/E1.md",
        ".devbench/verification-records/key/0001.json",
        ".devbench-worktrees/repo/E1/file.txt",
        "hook-logs.jsonl",
        "logs/orchestrator.log",
    ):
        path = workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("devbench writes this\n", encoding="utf-8")
    assert state_of(workspace, owned=owned) == before

    (workspace / "app.py").write_text("print('source')\n", encoding="utf-8")
    assert state_of(workspace, owned=owned).worktree_tree != before.worktree_tree


def test_a_declared_exclude_glob_does_not_change_the_state(tmp_repo_dir: Path) -> None:
    before = state_of(tmp_repo_dir, declared=["generated/**"])

    (tmp_repo_dir / "generated").mkdir()
    (tmp_repo_dir / "generated" / "out.txt").write_text("generated\n", encoding="utf-8")
    assert state_of(tmp_repo_dir, declared=["generated/**"]) == before

    (tmp_repo_dir / "kept.txt").write_text("kept\n", encoding="utf-8")
    assert state_of(tmp_repo_dir, declared=["generated/**"]).worktree_tree != before.worktree_tree


def test_an_excluded_tracked_edit_keeps_both_trees_equal(tmp_repo_dir: Path) -> None:
    before = state_of(tmp_repo_dir, declared=["README.md"])

    (tmp_repo_dir / "README.md").write_text("# Edited but excluded\n", encoding="utf-8")
    now = state_of(tmp_repo_dir, declared=["README.md"])

    assert now == before
    assert now.staged_tree == now.worktree_tree


def test_unmerged_entries_are_refused_with_a_clear_error(tmp_repo_dir: Path) -> None:
    blobs = [
        git_with_input(tmp_repo_dir, ["hash-object", "-w", "--stdin"], text)
        for text in ("base\n", "ours\n", "theirs\n")
    ]
    entries = "".join(f"100644 {blob} {stage}\tconflicted.txt\n" for stage, blob in enumerate(blobs, start=1))
    git_with_input(tmp_repo_dir, ["update-index", "--index-info"], entries)

    with pytest.raises(CodeStateError, match=r"has unmerged paths: conflicted\.txt"):
        state_of(tmp_repo_dir)


def test_a_write_tree_failure_that_is_not_a_conflict_is_reported_as_it_is(tmp_repo_dir: Path) -> None:
    missing_blob = "1" * 40
    git(tmp_repo_dir, "update-index", "--add", "--cacheinfo", f"100644,{missing_blob},missing.txt")

    with pytest.raises(CodeStateError, match=r"git write-tree failed in .* \(exit \d+\)"):
        state_of(tmp_repo_dir)


def test_a_path_that_is_not_a_repository_is_refused(tmp_path: Path) -> None:
    with pytest.raises(CodeStateError, match="not a git repository"):
        state_of(tmp_path)


def test_a_checkout_symlink_resolves_to_the_toplevel(tmp_repo_dir: Path, tmp_path: Path) -> None:
    (tmp_repo_dir / "sub").mkdir()
    link = tmp_path / "checkout-link"
    link.symlink_to(tmp_repo_dir, target_is_directory=True)

    assert state.resolve_toplevel(link) == tmp_repo_dir.resolve()
    assert state.resolve_toplevel(tmp_repo_dir / "sub") == tmp_repo_dir.resolve()

    (tmp_repo_dir / "new.txt").write_text("new\n", encoding="utf-8")
    assert state_of(link) == state_of(tmp_repo_dir) == state_of(tmp_repo_dir / "sub")
