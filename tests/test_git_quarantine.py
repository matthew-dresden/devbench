"""Tests for quarantining foreign uncommitted work out of the shared checkout.

The single-branch modes run every work unit in one shared checkout, so a unit
that blocks leaves its uncommitted changes for the next unit to inherit.
devbench runs unattended, so that residue is stashed out of the way rather
than reported to a stopped run. The stash must be non-destructive: executor
output is expensive and a blocked unit's work is often correct and merely
waiting on a dependency.
"""

from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path

import pytest
import suite_support
from git_identity import ensure_identity

from devbench import git_quarantine
from devbench.git_quarantine import (
    CHECKPOINT_REF_PREFIX,
    QUARANTINE_STASH_PREFIX,
    UNATTRIBUTED_OWNER,
    _paths_with_local_work,
    checkpoint_ref,
    checkpoint_work,
    checkpoint_work_for,
    find_checkpoint,
    find_quarantine_stash,
    group_paths_by_owner,
    quarantine_paths,
    restore_quarantine,
)


def _current_branch(repo: Path) -> str:
    """Return *repo*'s checked-out branch name.

    Stash subjects embed the branch (``"On <branch>: ..."``), and this suite
    compares those subjects verbatim. The name is whatever ``git init`` chose,
    which follows the host's ``init.defaultBranch`` -- ``master`` on a stock
    install, ``main`` where the operator or the distro set it. Asserting either
    literal makes the suite pass or fail on git configuration rather than on
    quarantine behaviour. Reading it back keeps the assertion about the parts
    this suite actually owns: the prefix, the owner and the claiming unit.
    """
    return subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _repo(tmp_path: Path, files: dict[str, str]) -> Path:
    """Create a git repo with *files* committed as the baseline."""
    repo = tmp_path / "checkout"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    ensure_identity(repo)
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "baseline"], cwd=repo, check=True, capture_output=True)
    return repo


def _porcelain(repo: Path) -> list[str]:
    out = subprocess.run(["git", "status", "--porcelain"], cwd=repo, check=True, capture_output=True, text=True)
    return sorted(line[3:] for line in out.stdout.splitlines() if line.strip())


def _stash_subjects(repo: Path) -> list[str]:
    out = subprocess.run(["git", "stash", "list", "--format=%gs"], cwd=repo, check=True, capture_output=True, text=True)
    return [line for line in out.stdout.splitlines() if line.strip()]


class TestGroupPathsByOwner:
    def test_path_is_attributed_to_the_unit_that_declares_it(self) -> None:
        grouped = group_paths_by_owner(
            ["src/a.py", "docs/b.md"],
            {"E1-F1-S1-T1": ["src/a.py"], "E1-F1-S1-T2": ["docs/b.md"]},
        )
        assert grouped == {"E1-F1-S1-T1": ["src/a.py"], "E1-F1-S1-T2": ["docs/b.md"]}

    def test_undeclared_path_falls_to_the_unattributed_bucket(self) -> None:
        grouped = group_paths_by_owner(["src/orphan.py"], {"E1-F1-S1-T1": ["src/a.py"]})
        assert grouped == {UNATTRIBUTED_OWNER: ["src/orphan.py"]}

    def test_paths_are_sorted_within_each_owner(self) -> None:
        grouped = group_paths_by_owner(["src/z.py", "src/a.py"], {"E1-F1-S1-T1": ["src/a.py", "src/z.py"]})
        assert grouped == {"E1-F1-S1-T1": ["src/a.py", "src/z.py"]}

    def test_overlapping_declarations_resolve_deterministically(self) -> None:
        """The manifest-conflict rule prevents this; attribution must still be stable."""
        manifests = {"E1-F1-S1-T2": ["src/a.py"], "E1-F1-S1-T1": ["src/a.py"]}
        first = group_paths_by_owner(["src/a.py"], manifests)
        second = group_paths_by_owner(["src/a.py"], manifests)
        assert first == second == {"E1-F1-S1-T1": ["src/a.py"]}

    def test_empty_paths_yield_no_groups(self) -> None:
        assert group_paths_by_owner([], {"E1-F1-S1-T1": ["src/a.py"]}) == {}


class TestQuarantinePaths:
    def test_no_paths_creates_no_stash(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"src/a.py": "x\n"})
        assert quarantine_paths(repo, [], {}, "E1-F1-S1-T1") == []
        assert _stash_subjects(repo) == []

    def test_modified_tracked_file_leaves_the_worktree(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("sibling work\n", encoding="utf-8")
        quarantine_paths(repo, ["src/a.py"], {}, "E1-F1-S1-T1")
        assert _porcelain(repo) == []
        assert (repo / "src/a.py").read_text(encoding="utf-8") == "baseline\n"

    def test_untracked_file_is_captured(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/new.py").write_text("brand new\n", encoding="utf-8")
        quarantine_paths(repo, ["src/new.py"], {}, "E1-F1-S1-T1")
        assert _porcelain(repo) == []
        assert not (repo / "src/new.py").exists()

    def test_staged_file_is_captured(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("staged work\n", encoding="utf-8")
        subprocess.run(["git", "add", "src/a.py"], cwd=repo, check=True, capture_output=True)
        quarantine_paths(repo, ["src/a.py"], {}, "E1-F1-S1-T1")
        assert _porcelain(repo) == []

    def test_quarantined_content_is_recoverable(self, tmp_path: Path) -> None:
        """Non-destructive is the whole point: a blocked unit's work is often correct."""
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        work = "expensive executor output\n"
        (repo / "src/a.py").write_text(work, encoding="utf-8")
        quarantine_paths(repo, ["src/a.py"], {}, "E1-F1-S1-T1")
        subprocess.run(["git", "stash", "pop"], cwd=repo, check=True, capture_output=True)
        assert (repo / "src/a.py").read_text(encoding="utf-8") == work

    def test_paths_outside_the_named_set_are_untouched(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"src/a.py": "baseline\n", "src/keep.py": "baseline\n"})
        (repo / "src/a.py").write_text("quarantine me\n", encoding="utf-8")
        (repo / "src/keep.py").write_text("leave me alone\n", encoding="utf-8")
        quarantine_paths(repo, ["src/a.py"], {}, "E1-F1-S1-T1")
        assert (repo / "src/keep.py").read_text(encoding="utf-8") == "leave me alone\n"
        assert _porcelain(repo) == ["src/keep.py"]

    def test_stash_message_names_owner_and_claiming_unit(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("sibling work\n", encoding="utf-8")
        records = quarantine_paths(repo, ["src/a.py"], {"E1-F1-S1-T9": ["src/a.py"]}, "E1-F1-S1-T1")
        assert len(records) == 1
        assert records[0].owner_id == "E1-F1-S1-T9"
        assert records[0].paths == ("src/a.py",)
        subject = _stash_subjects(repo)[0]
        assert f"{QUARANTINE_STASH_PREFIX}:E1-F1-S1-T9" in subject
        assert "displaced by claim of E1-F1-S1-T1" in subject

    def test_each_owner_gets_its_own_entry(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"src/a.py": "baseline\n", "src/b.py": "baseline\n"})
        (repo / "src/a.py").write_text("owned by T8\n", encoding="utf-8")
        (repo / "src/b.py").write_text("owned by T9\n", encoding="utf-8")
        records = quarantine_paths(
            repo,
            ["src/a.py", "src/b.py"],
            {"E1-F1-S1-T8": ["src/a.py"], "E1-F1-S1-T9": ["src/b.py"]},
            "E1-F1-S1-T1",
        )
        assert [r.owner_id for r in records] == ["E1-F1-S1-T8", "E1-F1-S1-T9"]
        assert len(_stash_subjects(repo)) == 2
        assert _porcelain(repo) == []

    def test_git_failure_raises_rather_than_reporting_success(self, tmp_path: Path) -> None:
        """A swallowed failure would hand the claiming unit the tree it was meant to clear."""
        not_a_repo = tmp_path / "plain"
        not_a_repo.mkdir()
        (not_a_repo / "a.py").write_text("x\n", encoding="utf-8")
        with pytest.raises(RuntimeError, match="quarantine: git stash push"):
            quarantine_paths(not_a_repo, ["a.py"], {}, "E1-F1-S1-T1")

    def test_timeout_raises_runtime_error(self, tmp_path: Path) -> None:
        from unittest.mock import patch

        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("sibling work\n", encoding="utf-8")
        with (
            patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="git", timeout=1)),
            pytest.raises(RuntimeError, match="timed out"),
        ):
            quarantine_paths(repo, ["src/a.py"], {}, "E1-F1-S1-T1")


class TestFindQuarantineStash:
    def test_none_when_the_owner_has_no_quarantine(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        assert find_quarantine_stash(repo, "E1-F1-S1-T1") is None

    def test_owners_own_entry_is_found(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("work\n", encoding="utf-8")
        quarantine_paths(repo, ["src/a.py"], {"E1-F1-S1-T1": ["src/a.py"]}, "E1-F1-S1-T2")
        assert find_quarantine_stash(repo, "E1-F1-S1-T1") == "stash@{0}"

    def test_another_owners_entry_is_not_returned(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("work\n", encoding="utf-8")
        quarantine_paths(repo, ["src/a.py"], {"E1-F1-S1-T1": ["src/a.py"]}, "E1-F1-S1-T2")
        assert find_quarantine_stash(repo, "E9-F9-S9-T9") is None

    def test_a_human_stash_is_never_matched(self, tmp_path: Path) -> None:
        """Only devbench-created entries are eligible; a hand-made stash is the operator's."""
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("human work\n", encoding="utf-8")
        subprocess.run(
            ["git", "stash", "push", "--message", "E1-F1-S1-T1 my own notes"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        assert find_quarantine_stash(repo, "E1-F1-S1-T1") is None

    def test_most_recent_entry_wins_when_an_owner_was_displaced_twice(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        manifests = {"E1-F1-S1-T1": ["src/a.py"]}
        (repo / "src/a.py").write_text("first attempt\n", encoding="utf-8")
        quarantine_paths(repo, ["src/a.py"], manifests, "E1-F1-S1-T2")
        (repo / "src/a.py").write_text("second attempt\n", encoding="utf-8")
        quarantine_paths(repo, ["src/a.py"], manifests, "E1-F1-S1-T3")
        # git pushes each new entry at stash@{0}, so index 0 is the newest.
        assert find_quarantine_stash(repo, "E1-F1-S1-T1") == "stash@{0}"


class TestRestoreQuarantine:
    def test_none_when_there_is_nothing_to_restore(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        assert restore_quarantine(repo, "E1-F1-S1-T1", {"src/a.py"}) is None

    def test_displaced_work_comes_back_into_the_worktree(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        work = "expensive executor output\n"
        (repo / "src/a.py").write_text(work, encoding="utf-8")
        quarantine_paths(repo, ["src/a.py"], {"E1-F1-S1-T1": ["src/a.py"]}, "E1-F1-S1-T2")
        assert (repo / "src/a.py").read_text(encoding="utf-8") == "baseline\n"

        record = restore_quarantine(repo, "E1-F1-S1-T1", {"src/a.py"})

        assert record is not None
        assert record.owner_id == "E1-F1-S1-T1"
        assert record.paths == ("src/a.py",)
        assert (repo / "src/a.py").read_text(encoding="utf-8") == work

    def test_untracked_work_comes_back(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/new.py").write_text("brand new\n", encoding="utf-8")
        quarantine_paths(repo, ["src/new.py"], {"E1-F1-S1-T1": ["src/new.py"]}, "E1-F1-S1-T2")
        assert not (repo / "src/new.py").exists()

        restore_quarantine(repo, "E1-F1-S1-T1", {"src/new.py"})

        assert (repo / "src/new.py").read_text(encoding="utf-8") == "brand new\n"

    def test_staged_state_is_preserved_across_the_round_trip(self, tmp_path: Path) -> None:
        """The manifest-scope check reads the index, so staged-ness must survive."""
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("staged work\n", encoding="utf-8")
        subprocess.run(["git", "add", "src/a.py"], cwd=repo, check=True, capture_output=True)
        quarantine_paths(repo, ["src/a.py"], {"E1-F1-S1-T1": ["src/a.py"]}, "E1-F1-S1-T2")

        restore_quarantine(repo, "E1-F1-S1-T1", {"src/a.py"})

        staged = subprocess.run(
            ["git", "diff", "--cached", "--name-only"], cwd=repo, check=True, capture_output=True, text=True
        )
        assert staged.stdout.split() == ["src/a.py"]

    def test_the_entry_is_consumed_so_it_cannot_apply_twice(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("work\n", encoding="utf-8")
        quarantine_paths(repo, ["src/a.py"], {"E1-F1-S1-T1": ["src/a.py"]}, "E1-F1-S1-T2")

        restore_quarantine(repo, "E1-F1-S1-T1", {"src/a.py"})

        assert _stash_subjects(repo) == []
        assert restore_quarantine(repo, "E1-F1-S1-T1", {"src/a.py"}) is None

    def test_refuses_when_the_stash_holds_a_path_outside_the_manifest(self, tmp_path: Path) -> None:
        """Restoring out-of-scope work would recreate the contamination quarantine removes."""
        repo = _repo(tmp_path, {"src/a.py": "baseline\n", "src/b.py": "baseline\n"})
        (repo / "src/a.py").write_text("in scope\n", encoding="utf-8")
        (repo / "src/b.py").write_text("out of scope\n", encoding="utf-8")
        quarantine_paths(repo, ["src/a.py", "src/b.py"], {"E1-F1-S1-T1": ["src/a.py", "src/b.py"]}, "E1-F1-S1-T2")

        with pytest.raises(RuntimeError, match="outside its Changes Manifest"):
            restore_quarantine(repo, "E1-F1-S1-T1", {"src/a.py"})

        # The entry survives the refusal: nothing is lost when the restore declines.
        assert find_quarantine_stash(repo, "E1-F1-S1-T1") == "stash@{0}"

    def test_refuses_when_a_target_path_already_holds_local_work(self, tmp_path: Path) -> None:
        """A newer attempt in the tree outranks an older displaced one; never clobber it."""
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("older attempt\n", encoding="utf-8")
        quarantine_paths(repo, ["src/a.py"], {"E1-F1-S1-T1": ["src/a.py"]}, "E1-F1-S1-T2")
        (repo / "src/a.py").write_text("newer attempt\n", encoding="utf-8")

        with pytest.raises(RuntimeError, match="already holds uncommitted work"):
            restore_quarantine(repo, "E1-F1-S1-T1", {"src/a.py"})

        assert (repo / "src/a.py").read_text(encoding="utf-8") == "newer attempt\n"
        assert find_quarantine_stash(repo, "E1-F1-S1-T1") == "stash@{0}"

    def test_unattributed_work_is_never_restored(self, tmp_path: Path) -> None:
        """The unattributed bucket has no owner to hand it back to."""
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/orphan.py").write_text("nobody claims me\n", encoding="utf-8")
        quarantine_paths(repo, ["src/orphan.py"], {}, "E1-F1-S1-T2")

        assert restore_quarantine(repo, UNATTRIBUTED_OWNER, {"src/orphan.py"}) is None
        expected = (
            f"On {_current_branch(repo)}: {QUARANTINE_STASH_PREFIX}:{UNATTRIBUTED_OWNER}"
            ": displaced by claim of E1-F1-S1-T2"
        )
        assert _stash_subjects(repo) == [expected]


class TestCheckpointWork:
    def test_clean_checkout_produces_no_checkpoint(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        assert checkpoint_work(repo, "E1-F1-S1-T1") is None
        assert find_checkpoint(repo, "E1-F1-S1-T1") is None

    def test_in_flight_work_is_snapshotted_to_a_ref(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("in flight\n", encoding="utf-8")

        sha = checkpoint_work(repo, "E1-F1-S1-T1")

        assert sha is not None
        assert find_checkpoint(repo, "E1-F1-S1-T1") == sha

    def test_the_worktree_is_not_disturbed(self, tmp_path: Path) -> None:
        """Checkpointing runs at stop time; it must never move the files it snapshots."""
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("in flight\n", encoding="utf-8")

        checkpoint_work(repo, "E1-F1-S1-T1")

        assert (repo / "src/a.py").read_text(encoding="utf-8") == "in flight\n"
        assert _porcelain(repo) == ["src/a.py"]
        assert _stash_subjects(repo) == []

    def test_checkpoint_content_is_recoverable(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        work = "expensive executor output\n"
        (repo / "src/a.py").write_text(work, encoding="utf-8")

        sha = checkpoint_work(repo, "E1-F1-S1-T1")

        shown = subprocess.run(["git", "show", f"{sha}:src/a.py"], cwd=repo, check=True, capture_output=True, text=True)
        assert shown.stdout == work

    def test_checkpoint_survives_a_stash_clear(self, tmp_path: Path) -> None:
        """The whole reason for a ref: the stash stack is not a safe sole copy."""
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("expensive\n", encoding="utf-8")
        sha = checkpoint_work(repo, "E1-F1-S1-T1")
        quarantine_paths(repo, ["src/a.py"], {"E1-F1-S1-T1": ["src/a.py"]}, "E1-F1-S1-T2")

        subprocess.run(["git", "stash", "clear"], cwd=repo, check=True, capture_output=True)

        assert _stash_subjects(repo) == []
        assert find_checkpoint(repo, "E1-F1-S1-T1") == sha
        shown = subprocess.run(["git", "show", f"{sha}:src/a.py"], cwd=repo, check=True, capture_output=True, text=True)
        assert shown.stdout == "expensive\n"

    def test_a_newer_snapshot_supersedes_the_previous_one(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("first\n", encoding="utf-8")
        first = checkpoint_work(repo, "E1-F1-S1-T1")
        (repo / "src/a.py").write_text("second\n", encoding="utf-8")

        second = checkpoint_work(repo, "E1-F1-S1-T1")

        assert second != first
        assert find_checkpoint(repo, "E1-F1-S1-T1") == second

    def test_each_unit_gets_its_own_ref(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("t1 work\n", encoding="utf-8")
        first = checkpoint_work(repo, "E1-F1-S1-T1")
        (repo / "src/a.py").write_text("t2 work\n", encoding="utf-8")
        second = checkpoint_work(repo, "E1-F1-S1-T2")

        assert find_checkpoint(repo, "E1-F1-S1-T1") == first
        assert find_checkpoint(repo, "E1-F1-S1-T2") == second
        assert first != second

    def test_ref_name_is_namespaced_under_the_devbench_prefix(self) -> None:
        assert checkpoint_ref("E1-F1-S1-T1") == f"{CHECKPOINT_REF_PREFIX}/E1-F1-S1-T1"

    def test_the_ref_of_the_one_unit_holds_the_returned_sha(self, tmp_path: Path) -> None:
        """AC-17: ``checkpoint_work`` keeps its contract: the sha it returns is what the unit's checkpoint ref holds."""
        repo = _snapshot_repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("in flight\n", encoding="utf-8")

        sha = checkpoint_work(repo, "E1-F1-S1-T1")

        assert sha is not None
        assert _run_git(repo, "rev-parse", "refs/devbench/checkpoint/E1-F1-S1-T1").strip() == sha

    def test_a_git_failure_is_a_runtime_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        repo = _snapshot_repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("in flight\n", encoding="utf-8")
        _fail_git_at(monkeypatch, "commit-tree", "quarantine: git commit-tree failed in x (exit 128): boom")

        with pytest.raises(RuntimeError, match="commit-tree failed"):
            checkpoint_work(repo, "E1-F1-S1-T1")

        assert find_checkpoint(repo, "E1-F1-S1-T1") is None

    def test_an_invalid_unit_id_is_refused_before_git_runs(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _forbid_git(monkeypatch)

        with pytest.raises(ValueError, match="is not a valid ref component"):
            checkpoint_work(tmp_path, "a b")


INVALID_CHECKPOINT_IDS = [
    pytest.param("x:refs/heads/main", id="refspec"),
    pytest.param("../a", id="parent-directory"),
    pytest.param("a b", id="space"),
    pytest.param("abc\n", id="trailing-newline"),
    pytest.param("", id="empty"),
    pytest.param("-a", id="leading-hyphen"),
    pytest.param("a/b", id="slash"),
]


def _invalid_id_message(unit_id: str) -> str:
    """The text of the error for *unit_id*, spelled out here and not built by the code under test."""
    return f"checkpoint unit id {unit_id!r} is not a valid ref component; expected ^[A-Za-z0-9][A-Za-z0-9-]*$"


def _snapshot_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    """A repository on an explicit ``main`` with *files* committed as the baseline.

    A plain copy of a template that each worker builds once per set of files (``docs/testing.md``): a commit runs
    the operator's commit guard and costs seconds on a machine that has one.
    """

    def build(directory: Path) -> None:
        subprocess.run(["git", "init", "-q", "-b", "main", str(directory)], check=True, capture_output=True)
        ensure_identity(directory)
        for rel, content in files.items():
            target = directory / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        _run_git(directory, "add", "-A")
        _run_git(directory, "commit", "-q", "-m", "baseline")

    template = suite_support.TEMPLATES.get(f"checkpoint-snapshot:{json.dumps(files, sort_keys=True)}", build)
    return suite_support.copy_repository_template(template, tmp_path / "checkout")


def _run_git(repo: Path, *args: str) -> str:
    """Run git in *repo* and return its standard output unchanged."""
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def _fail_git_at(monkeypatch: pytest.MonkeyPatch, subcommand: str, message: str) -> None:
    """Make the module's git helper raise ``RuntimeError(message)`` for *subcommand* and run every other command."""
    real = git_quarantine._git

    def failing(repo_path: Path, args: list[str], **kwargs: object) -> str:
        if args[0] == subcommand:
            raise RuntimeError(message)
        return real(repo_path, args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("devbench.git_quarantine._git", failing)


def _forbid_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make any git command of the module fail the test: a row that proves nothing ran before an error."""

    def refuse(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("no git command may run")

    monkeypatch.setattr("devbench.git_quarantine._git", refuse)


def _snapshot_tree_names(repo: Path, sha: str) -> list[str]:
    return sorted(_run_git(repo, "ls-tree", "-r", "--name-only", sha).splitlines())


class TestCheckpointSnapshotContent:
    """A snapshot is one commit over a temporary index: the whole tree, ignored files out, nothing else touched."""

    def test_the_tree_holds_tracked_staged_and_untracked_files_but_not_ignored_ones(self, tmp_path: Path) -> None:
        """AC-17: content, parent and message, and the index, status and stash list unchanged."""
        repo = _snapshot_repo(tmp_path, {"src/a.py": "baseline\n", "src/b.py": "keep\n", ".gitignore": "ignored.env\n"})
        (repo / "src/a.py").write_text("modified\n", encoding="utf-8")
        (repo / "staged.py").write_text("staged\n", encoding="utf-8")
        _run_git(repo, "add", "staged.py")
        (repo / "untracked.py").write_text("untracked\n", encoding="utf-8")
        (repo / "ignored.env").write_text("secret\n", encoding="utf-8")
        head = _run_git(repo, "rev-parse", "HEAD").strip()
        staged_before = _run_git(repo, "ls-files", "--stage")
        status_before = _run_git(repo, "status", "--porcelain")

        sha = checkpoint_work(repo, "E1-F1-S1-T1")

        assert sha is not None
        assert _snapshot_tree_names(repo, sha) == [".gitignore", "src/a.py", "src/b.py", "staged.py", "untracked.py"]
        assert _run_git(repo, "show", f"{sha}:src/a.py") == "modified\n"
        assert _run_git(repo, "rev-list", "--parents", "-n", "1", sha).split() == [sha, head]
        assert _run_git(repo, "log", "-1", "--format=%s", sha).strip() == "devbench-checkpoint:E1-F1-S1-T1"
        assert _run_git(repo, "ls-files", "--stage") == staged_before
        assert _run_git(repo, "status", "--porcelain") == status_before
        assert _stash_subjects(repo) == []
        assert (repo / "ignored.env").read_text(encoding="utf-8") == "secret\n"

    def test_an_untracked_only_tree_yields_a_checkpoint(self, tmp_path: Path) -> None:
        repo = _snapshot_repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "new.py").write_text("new\n", encoding="utf-8")

        sha = checkpoint_work(repo, "E1-F1-S1-T1")

        assert sha is not None
        assert _snapshot_tree_names(repo, sha) == ["new.py", "src/a.py"]
        assert find_checkpoint(repo, "E1-F1-S1-T1") == sha

    def test_a_clean_tree_yields_none_and_no_ref(self, tmp_path: Path) -> None:
        repo = _snapshot_repo(tmp_path, {"src/a.py": "baseline\n"})

        assert checkpoint_work(repo, "E1-F1-S1-T1") is None
        assert find_checkpoint(repo, "E1-F1-S1-T1") is None

    def test_a_tree_with_only_an_ignored_file_is_clean(self, tmp_path: Path) -> None:
        repo = _snapshot_repo(tmp_path, {".gitignore": "ignored.env\n"})
        (repo / "ignored.env").write_text("secret\n", encoding="utf-8")

        assert checkpoint_work(repo, "E1-F1-S1-T1") is None
        assert find_checkpoint(repo, "E1-F1-S1-T1") is None

    def test_a_deleted_tracked_file_is_absent_from_the_snapshot_tree(self, tmp_path: Path) -> None:
        repo = _snapshot_repo(tmp_path, {"src/a.py": "baseline\n", "src/b.py": "to delete\n"})
        (repo / "src/b.py").unlink()

        sha = checkpoint_work(repo, "E1-F1-S1-T1")

        assert sha is not None
        assert _snapshot_tree_names(repo, sha) == ["src/a.py"]

    def test_a_detached_head_is_the_parent(self, tmp_path: Path) -> None:
        repo = _snapshot_repo(tmp_path, {"src/a.py": "baseline\n"})
        _run_git(repo, "checkout", "-q", "--detach")
        _run_git(repo, "branch", "-q", "-D", "main")
        detached = _run_git(repo, "rev-parse", "HEAD").strip()
        (repo / "src/a.py").write_text("third\n", encoding="utf-8")

        sha = checkpoint_work(repo, "E1-F1-S1-T1")

        assert sha is not None
        assert _run_git(repo, "rev-parse", f"{sha}^").strip() == detached
        assert _run_git(repo, "for-each-ref", "refs/heads").strip() == ""

    def test_a_force_added_ignored_file_is_in_the_snapshot(self, tmp_path: Path) -> None:
        """A file the operator staged with ``add -f`` is in the real index, so the copied index carries it along."""
        repo = _snapshot_repo(tmp_path, {"src/a.py": "baseline\n", ".gitignore": "forced.env\n"})
        (repo / "forced.env").write_text("forced\n", encoding="utf-8")
        _run_git(repo, "add", "-f", "forced.env")

        sha = checkpoint_work(repo, "E1-F1-S1-T1")

        assert sha is not None
        assert _snapshot_tree_names(repo, sha) == [".gitignore", "forced.env", "src/a.py"]

    def test_a_signing_default_with_no_key_does_not_break_the_snapshot(self, tmp_path: Path) -> None:
        repo = _snapshot_repo(tmp_path, {"src/a.py": "baseline\n"})
        _run_git(repo, "config", "commit.gpgsign", "true")
        _run_git(repo, "config", "gpg.program", "false")
        (repo / "src/a.py").write_text("in flight\n", encoding="utf-8")

        sha = checkpoint_work(repo, "E1-F1-S1-T1")

        assert sha is not None
        assert _run_git(repo, "cat-file", "-p", sha).count("gpgsig") == 0

    def test_a_configured_excludes_file_is_honoured(self, tmp_path: Path) -> None:
        repo = _snapshot_repo(tmp_path, {"src/a.py": "baseline\n"})
        excludes = tmp_path / "global-excludes"
        excludes.write_text("*.log\n", encoding="utf-8")
        _run_git(repo, "config", "core.excludesFile", str(excludes))
        (repo / "debug.log").write_text("noise\n", encoding="utf-8")
        (repo / "kept.py").write_text("kept\n", encoding="utf-8")

        sha = checkpoint_work(repo, "E1-F1-S1-T1")

        assert sha is not None
        assert _snapshot_tree_names(repo, sha) == ["kept.py", "src/a.py"]

    def test_a_repository_with_no_index_file_still_yields_a_checkpoint(self, tmp_path: Path) -> None:
        repo = _snapshot_repo(tmp_path, {"src/a.py": "baseline\n", "src/b.py": "keep\n"})
        (repo / "src/a.py").write_text("in flight\n", encoding="utf-8")
        (repo / ".git" / "index").unlink()

        sha = checkpoint_work(repo, "E1-F1-S1-T1")

        assert sha is not None
        assert _snapshot_tree_names(repo, sha) == ["src/a.py", "src/b.py"]
        assert _run_git(repo, "show", f"{sha}:src/a.py") == "in flight\n"
        assert not (repo / ".git" / "index").exists()

    def test_an_unborn_head_is_a_runtime_error(self, tmp_path: Path) -> None:
        repo = tmp_path / "fresh"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True, capture_output=True)
        ensure_identity(repo)
        (repo / "a.py").write_text("a\n", encoding="utf-8")

        with pytest.raises(RuntimeError, match="rev-parse"):
            checkpoint_work(repo, "E1-F1-S1-T1")

        assert find_checkpoint(repo, "E1-F1-S1-T1") is None

    def test_a_linked_worktree_snapshots_through_its_own_git_directory(self, tmp_path: Path) -> None:
        repo = _snapshot_repo(tmp_path, {"src/a.py": "baseline\n"})
        linked = tmp_path / "linked"
        _run_git(repo, "worktree", "add", "-q", "-b", "side", str(linked))
        (linked / "src/a.py").write_text("in the linked tree\n", encoding="utf-8")

        sha = checkpoint_work(linked, "E1-F1-S1-T1")

        assert sha is not None
        assert _run_git(repo, "show", f"{sha}:src/a.py") == "in the linked tree\n"
        assert _run_git(repo, "rev-parse", f"{sha}^").strip() == _run_git(linked, "rev-parse", "HEAD").strip()


class TestCheckpointSnapshotLeavesNothingBehind:
    """No temporary index directory and no lock file survives a success, a git failure or a timeout."""

    @staticmethod
    def _git_directory_state(repo: Path) -> tuple[list[str], list[str]]:
        git_dir = repo / ".git"
        top_level = sorted(path.name for path in git_dir.iterdir())
        locks = sorted(str(path.relative_to(git_dir)) for path in git_dir.rglob("*.lock"))
        return top_level, locks

    def test_the_git_directory_is_as_it_was_after_a_success(self, tmp_path: Path) -> None:
        repo = _snapshot_repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("in flight\n", encoding="utf-8")
        before = self._git_directory_state(repo)

        assert checkpoint_work(repo, "E1-F1-S1-T1") is not None

        assert self._git_directory_state(repo) == before
        assert self._git_directory_state(repo)[1] == []

    @pytest.mark.parametrize(
        ("subcommand", "failure"),
        [
            pytest.param("add", "quarantine: git add -A failed in x (exit 128): fatal: boom", id="git-failure-at-add"),
            pytest.param("write-tree", "quarantine: git write-tree timed out in x", id="timeout-at-write-tree"),
            pytest.param(
                "update-ref", "quarantine: git update-ref failed in x (exit 1): boom", id="failure-at-update-ref"
            ),
        ],
    )
    def test_the_git_directory_is_as_it_was_after_a_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, subcommand: str, failure: str
    ) -> None:
        repo = _snapshot_repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("in flight\n", encoding="utf-8")
        before = self._git_directory_state(repo)
        _fail_git_at(monkeypatch, subcommand, failure)

        with pytest.raises(RuntimeError) as raised:
            checkpoint_work(repo, "E1-F1-S1-T1")

        assert str(raised.value) == failure
        assert self._git_directory_state(repo) == before
        assert self._git_directory_state(repo)[1] == []

    @pytest.mark.parametrize("operation", ["mkdtemp", "copyfile"])
    def test_a_file_system_failure_is_a_runtime_error_and_leaves_the_git_directory_as_it_was(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
    ) -> None:
        """The callers pass over a ``RuntimeError`` or a ``ValueError``: a full disk must not escape as ``OSError``."""
        repo = _snapshot_repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("in flight\n", encoding="utf-8")
        before = self._git_directory_state(repo)

        def full_disk(*_args: object, **_kwargs: object) -> str:
            raise OSError(28, "No space left on device")

        module = git_quarantine.tempfile if operation == "mkdtemp" else git_quarantine.shutil
        monkeypatch.setattr(module, operation, full_disk)

        with pytest.raises(
            RuntimeError, match=r"^quarantine: cannot prepare the snapshot of .*No space left on device"
        ):
            checkpoint_work(repo, "E1-F1-S1-T1")

        assert find_checkpoint(repo, "E1-F1-S1-T1") is None
        assert self._git_directory_state(repo) == before


class TestCheckpointWorkFor:
    """One snapshot, one ref per owner, all in one transaction; every id is validated before any git command."""

    def test_two_owners_get_two_refs_that_point_at_one_commit(self, tmp_path: Path) -> None:
        """AC-17 (several owners): ids are sorted and de-duplicated and the message lists them in that order."""
        repo = _snapshot_repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("in flight\n", encoding="utf-8")

        sha = checkpoint_work_for(repo, ["B", "A", "A"])

        assert sha is not None
        assert find_checkpoint(repo, "A") == sha
        assert find_checkpoint(repo, "B") == sha
        assert _run_git(repo, "log", "-1", "--format=%s", sha).strip() == "devbench-checkpoint:A,B"
        assert sorted(_run_git(repo, "for-each-ref", "--format=%(refname)", "refs/devbench/").splitlines()) == [
            "refs/devbench/checkpoint/A",
            "refs/devbench/checkpoint/B",
        ]

    def test_a_clean_tree_with_several_owners_writes_no_ref(self, tmp_path: Path) -> None:
        repo = _snapshot_repo(tmp_path, {"src/a.py": "baseline\n"})

        assert checkpoint_work_for(repo, ["A", "B"]) is None
        assert _run_git(repo, "for-each-ref", "refs/devbench/") == ""

    def test_an_empty_list_is_refused_before_any_git_command(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _forbid_git(monkeypatch)

        with pytest.raises(ValueError, match="at least one unit id"):
            checkpoint_work_for(tmp_path, [])

    @pytest.mark.parametrize("unit_id", INVALID_CHECKPOINT_IDS)
    def test_an_invalid_id_is_refused_with_the_exact_text_before_any_git_command(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, unit_id: str
    ) -> None:
        _forbid_git(monkeypatch)

        with pytest.raises(ValueError) as raised:
            checkpoint_work_for(tmp_path, [unit_id])

        assert str(raised.value) == _invalid_id_message(unit_id)

    @pytest.mark.parametrize("unit_id", INVALID_CHECKPOINT_IDS)
    def test_checkpoint_ref_refuses_the_same_ids_with_the_same_text(self, unit_id: str) -> None:
        with pytest.raises(ValueError) as raised:
            checkpoint_ref(unit_id)

        assert str(raised.value) == _invalid_id_message(unit_id)

    def test_one_invalid_id_among_valid_ones_writes_no_ref_at_all(self, tmp_path: Path) -> None:
        repo = _snapshot_repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("in flight\n", encoding="utf-8")

        with pytest.raises(ValueError):
            checkpoint_work_for(repo, ["A", "bad id", "B"])

        assert _run_git(repo, "for-each-ref", "refs/devbench/") == ""

    def test_a_ref_that_cannot_be_written_leaves_no_owner_with_a_ref(self, tmp_path: Path) -> None:
        """The transaction is all or nothing: a conflict at the last id stops the first id's ref as well."""
        repo = _snapshot_repo(tmp_path, {"src/a.py": "baseline\n"})
        head = _run_git(repo, "rev-parse", "HEAD").strip()
        _run_git(repo, "update-ref", "refs/devbench/checkpoint/B/x", head)
        (repo / "src/a.py").write_text("in flight\n", encoding="utf-8")

        with pytest.raises(RuntimeError, match="update-ref"):
            checkpoint_work_for(repo, ["A", "B"])

        assert find_checkpoint(repo, "A") is None
        assert _run_git(repo, "for-each-ref", "--format=%(refname)", "refs/devbench/").splitlines() == [
            "refs/devbench/checkpoint/B/x"
        ]

    def test_two_threads_for_different_units_both_get_a_sha_and_a_ref(self, tmp_path: Path) -> None:
        """AC-18, snapshot half: concurrent snapshots of one repository do not collide."""
        repo = _snapshot_repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("in flight\n", encoding="utf-8")
        barrier = threading.Barrier(2, timeout=30)
        results: dict[str, str | None] = {}
        failures: list[Exception] = []

        def snapshot(unit_id: str) -> None:
            try:
                barrier.wait()
                results[unit_id] = checkpoint_work_for(repo, [unit_id])
            except Exception as exc:
                failures.append(exc)

        threads = [threading.Thread(target=snapshot, args=(unit_id,), daemon=True) for unit_id in ("U-1", "U-2")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        assert not any(thread.is_alive() for thread in threads)
        assert failures == []
        assert set(results) == {"U-1", "U-2"}
        assert all(sha is not None for sha in results.values())
        assert find_checkpoint(repo, "U-1") == results["U-1"]
        assert find_checkpoint(repo, "U-2") == results["U-2"]


class TestRestoreEdgeCases:
    def test_no_paths_means_nothing_is_reported_dirty(self, tmp_path: Path) -> None:
        """Guard for the empty case: `git status -- ` with no pathspec scans everything."""
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        (repo / "src/a.py").write_text("dirty\n", encoding="utf-8")
        assert _paths_with_local_work(repo, ()) == ()

    def test_stash_listing_lines_without_the_separator_are_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A malformed listing line must not crash the lookup or mint a false match."""
        repo = _repo(tmp_path, {"src/a.py": "baseline\n"})
        monkeypatch.setattr(
            "devbench.git_quarantine._git",
            lambda _repo, _args: "garbage-without-separator\n",
        )
        assert find_quarantine_stash(repo, "E1-F1-S1-T1") is None
