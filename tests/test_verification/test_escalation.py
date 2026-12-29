"""The paths a code state changed since ``HEAD``, and the escalation globs that are matched against them in git."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path
from unittest import mock

import pytest
from test_integration.conftest import commit_file, git

from devbench.constants import VERIFICATION_DRIFT_PATHS_MAX
from devbench.verification import state
from devbench.verification.state import CodeStateError, compute_code_state


def listed(
    repo: Path, *, owned: Sequence[str] = (), declared: Sequence[str] = (), globs: Sequence[str] = ()
) -> list[str]:
    """The changed paths of the current worktree tree of ``repo``, sorted; ``globs`` narrow them as escalation does."""
    tree = compute_code_state(repo, state.build_exclude_pathspecs(owned, declared)).worktree_tree
    return sorted(state.changed_paths(repo, tree, state.build_escalation_pathspecs(globs)))


def write(repo: Path, relpath: str, text: str = "x\n") -> None:
    path = repo / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_a_clean_tree_has_no_changed_paths(tmp_repo_dir: Path) -> None:
    assert listed(tmp_repo_dir) == []


def test_modified_untracked_and_deleted_paths_are_listed(tmp_repo_dir: Path) -> None:
    commit_file(tmp_repo_dir, "docs/gone.md", "gone\n", "add a file that is deleted later")
    write(tmp_repo_dir, "README.md", "# Edited\n")
    write(tmp_repo_dir, "src/new.py")
    (tmp_repo_dir / "docs" / "gone.md").unlink()

    assert listed(tmp_repo_dir) == ["README.md", "docs/gone.md", "src/new.py"]


def test_a_path_staged_and_then_edited_again_is_listed_once(tmp_repo_dir: Path) -> None:
    write(tmp_repo_dir, "staged.py", "one\n")
    git(tmp_repo_dir, "add", "staged.py")
    write(tmp_repo_dir, "staged.py", "two\n")

    assert listed(tmp_repo_dir) == ["staged.py"]


def test_every_changed_path_is_listed_with_no_limit(tmp_repo_dir: Path) -> None:
    count = VERIFICATION_DRIFT_PATHS_MAX + 5
    for number in range(count):
        write(tmp_repo_dir, f"many/file-{number:03}.txt")

    assert len(listed(tmp_repo_dir)) == count


def test_devbench_owned_and_declared_excluded_paths_are_not_listed(tmp_repo_dir: Path) -> None:
    write(tmp_repo_dir, ".devbench/records/one.json")
    write(tmp_repo_dir, "logs/orchestrator.log")
    write(tmp_repo_dir, "generated/out.txt")
    write(tmp_repo_dir, "kept.txt")

    assert listed(tmp_repo_dir, owned=[".devbench", "logs/orchestrator.log"], declared=["generated/**"]) == ["kept.txt"]


def test_names_with_a_space_a_leading_space_and_a_newline_come_back_intact(tmp_repo_dir: Path) -> None:
    names = ["a b.txt", " leading.txt", "line\nbreak.txt", "trailing .txt"]
    for name in names:
        write(tmp_repo_dir, name)

    assert listed(tmp_repo_dir) == sorted(names)


@pytest.mark.parametrize(
    ("entry", "expected"),
    [("HEAD", ["HEAD", "src/new.py"]), ("HEAD/inner.txt", ["HEAD/inner.txt", "src/new.py"])],
    ids=["file", "directory"],
)
def test_a_root_entry_named_like_a_revision_is_a_changed_path_and_not_an_ambiguous_argument(
    tmp_repo_dir: Path, entry: str, expected: list[str]
) -> None:
    write(tmp_repo_dir, entry)
    write(tmp_repo_dir, "src/new.py")

    assert listed(tmp_repo_dir) == expected
    assert listed(tmp_repo_dir, globs=["src/**"]) == ["src/new.py"]


def test_a_subdirectory_checkout_gives_paths_relative_to_the_repository_root(tmp_repo_dir: Path) -> None:
    write(tmp_repo_dir, "pkg/mod.py")
    write(tmp_repo_dir, "other/file.txt")
    toplevel = state.resolve_toplevel(tmp_repo_dir / "pkg")
    tree = compute_code_state(toplevel, []).worktree_tree

    everything = state.changed_paths(toplevel, tree)
    matched = state.changed_paths(toplevel, tree, state.build_escalation_pathspecs(["pkg/**"]))

    assert sorted(everything) == ["other/file.txt", "pkg/mod.py"]
    assert matched == ["pkg/mod.py"]


def test_a_repository_with_no_commit_cannot_be_listed(tmp_path: Path) -> None:
    repo = tmp_path / "fresh"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    write(repo, "notes.txt")
    tree = compute_code_state(repo, []).worktree_tree

    with pytest.raises(CodeStateError, match="diff-tree"):
        state.changed_paths(repo, tree)


@pytest.mark.parametrize(
    ("glob", "changed", "expected"),
    [
        ("src/**", ["src/x.py", "src/a/b/c.py", "other/src/x.py", "srcx/y.py"], ["src/a/b/c.py", "src/x.py"]),
        ("**/*.sql", ["db/m/one.sql", "two.sql", "db/m/readme.md"], ["db/m/one.sql", "two.sql"]),
        ("Makefile", ["Makefile", "sub/Makefile"], ["Makefile"]),
        ("src/*.py", ["src/x.py", "src/a/y.py"], ["src/x.py"]),
        ("src/**", ["docs/readme.md"], []),
    ],
    ids=[
        "double-star-nested",
        "double-star-prefix",
        "top-level-literal",
        "single-star-stays-in-a-directory",
        "no-match",
    ],
)
def test_an_escalation_glob_is_matched_by_git_with_double_star_as_git_reads_it(
    tmp_repo_dir: Path, glob: str, changed: list[str], expected: list[str]
) -> None:
    for name in changed:
        write(tmp_repo_dir, name)

    assert listed(tmp_repo_dir, globs=[glob]) == expected


def test_several_globs_are_matched_in_one_listing(tmp_repo_dir: Path) -> None:
    for name in ("pyproject.toml", "docs/a.md", "src/b.py", "other.txt"):
        write(tmp_repo_dir, name)
    tree = compute_code_state(tmp_repo_dir, []).worktree_tree
    pathspecs = state.build_escalation_pathspecs(["pyproject.toml", "docs/**"])

    with mock.patch.object(state, "run_command", wraps=state.run_command) as git_calls:
        found = state.changed_paths(tmp_repo_dir, tree, pathspecs)

    assert sorted(found) == ["docs/a.md", "pyproject.toml"]
    assert git_calls.call_count == 1


def test_a_glob_is_a_git_pathspec_made_of_the_template_and_the_pattern() -> None:
    assert state.build_escalation_pathspecs(["pyproject.toml", "src/**"]) == [
        ":(glob)pyproject.toml",
        ":(glob)src/**",
    ]
    assert state.build_escalation_pathspecs([]) == []


@pytest.mark.parametrize(
    "pathspec", [":(bogus)x", ":(glob)../outside"], ids=["unknown-magic", "outside-the-repository"]
)
def test_a_pathspec_that_git_rejects_raises_the_code_state_error(tmp_repo_dir: Path, pathspec: str) -> None:
    tree = compute_code_state(tmp_repo_dir, []).worktree_tree

    with pytest.raises(CodeStateError, match="diff-tree"):
        state.changed_paths(tmp_repo_dir, tree, [pathspec])


def test_output_that_is_not_text_raises_the_code_state_error(tmp_repo_dir: Path) -> None:
    tree = compute_code_state(tmp_repo_dir, []).worktree_tree
    undecodable = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    with (
        mock.patch.object(state, "run_command", side_effect=undecodable),
        pytest.raises(CodeStateError, match="not text"),
    ):
        state.changed_paths(tmp_repo_dir, tree)


def test_the_listing_does_not_touch_the_real_index_or_the_working_tree(tmp_repo_dir: Path) -> None:
    write(tmp_repo_dir, "new.txt")
    before = (git(tmp_repo_dir, "status", "--porcelain"), (tmp_repo_dir / ".git" / "index").read_bytes())

    listed(tmp_repo_dir)

    assert (git(tmp_repo_dir, "status", "--porcelain"), (tmp_repo_dir / ".git" / "index").read_bytes()) == before
