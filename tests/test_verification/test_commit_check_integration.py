"""``GitOpsService.commit_local`` with the real check, the real service and real git repositories.

The declared commands are ``true``, ``false`` and a script that counts its runs, so each test counts how many times
the full tier ran and what the history looks like afterwards. The staged secret scan is replaced, because it is not
what is proved here; the push path has its own tests in ``tests/test_integration/test_commit_check_push.py``.
"""

from __future__ import annotations

import dataclasses
import queue
import shutil
from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest
from test_integration.conftest import git
from test_verification.conftest import (
    Arrivals,
    CommitCheck,
    commit_check_config,
    count_to,
    executions,
    run_in_threads,
    sh,
    wait_for,
)

from devbench.config_loader import VerificationRepoConfig, VerificationTierConfig
from devbench.constants import VERIFICATION_KEY_DISPLAY_LENGTH
from devbench.github import git_ops
from devbench.github.git_ops import GitOpsService
from devbench.verification import service
from devbench.verification.commit_check import VerificationRefusal
from devbench.verification.service import ensure_record

GIT_REPO = "example-org/git-repo"
OTHER_REPO = "example-org/devbench"
MESSAGE = "commit the unit"
MANIFEST = "src/app.py"
CALLERS = 8


@pytest.fixture
def bind(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., GitOpsService]:
    """Point the service of ``git_ops`` at a configuration and the workspace beside the repositories."""

    def bind_to(check: CommitCheck) -> GitOpsService:
        monkeypatch.setattr(git_ops, "RUNTIME_CONFIG", check.config)
        monkeypatch.setattr(git_ops, "WORKSPACE_ROOT", check.workspace)
        monkeypatch.setattr(git_ops, "BACKLOG_ROOT", check.workspace / "backlog")
        monkeypatch.setattr(git_ops, "BACKLOG_INDEX", check.workspace / "BACKLOG.md")
        monkeypatch.setattr(GitOpsService, "_refuse_staged_secrets", lambda self, repo_path: None)
        return GitOpsService()

    return bind_to


@pytest.fixture
def unit_check(make_check: Callable[..., CommitCheck]) -> Callable[..., CommitCheck]:
    """A :class:`CommitCheck` whose repository is the allowed ``GIT_REPO``."""

    def make(**config: object) -> CommitCheck:
        check = make_check(**config)
        return CommitCheck(check.repo, check.workspace, check.config, name=GIT_REPO)

    return make


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD")


def write_manifest_file(repo: Path, text: str) -> None:
    (repo / MANIFEST).parent.mkdir(parents=True, exist_ok=True)
    (repo / MANIFEST).write_text(text, encoding="utf-8")


def commit(service_: GitOpsService, check: CommitCheck) -> None:
    service_.commit_local(check.name, check.repo, "main", MESSAGE, manifest_files=[MANIFEST])


def subjects(repo: Path) -> list[str]:
    return git(repo, "log", "--format=%s").splitlines()


def test_no_record_and_a_failing_command_refuses_and_leaves_head_unchanged_with_one_fail_record(
    bind: Callable[..., GitOpsService], unit_check: Callable[..., CommitCheck], tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    check = unit_check(commands=(sh(f"echo run >> {counter}; exit 1"),))
    service_ = bind(check)
    before = head(check.repo)
    write_manifest_file(check.repo, "first\n")

    with pytest.raises(VerificationRefusal) as raised:
        commit(service_, check)

    assert (raised.value.reason, raised.value.result) == ("failed", "fail")
    assert head(check.repo) == before
    assert executions(counter) == 1
    assert check.results() == ["fail"]


def test_no_record_and_a_passing_command_runs_once_and_commits_the_verified_tree(
    bind: Callable[..., GitOpsService], unit_check: Callable[..., CommitCheck], tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    check = unit_check(commands=(count_to(counter),))
    service_ = bind(check)
    before = head(check.repo)
    write_manifest_file(check.repo, "first\n")

    commit(service_, check)

    (key_directory,) = check.key_directories()
    (stored,) = check.store().read_all(key_directory.name)
    assert executions(counter) == 1
    assert head(check.repo) != before
    assert subjects(check.repo)[0] == MESSAGE
    assert git(check.repo, "rev-parse", "HEAD^{tree}") == stored.record.key_components["worktree_tree"]
    assert stored.record.unit_id == "git-ops"


def test_a_matching_pass_commits_with_zero_commands(
    bind: Callable[..., GitOpsService], unit_check: Callable[..., CommitCheck], tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    check = unit_check(commands=(count_to(counter),))
    service_ = bind(check)
    write_manifest_file(check.repo, "first\n")
    check.record_as_another_consumer()
    assert executions(counter) == 1

    commit(service_, check)

    assert executions(counter) == 1
    assert subjects(check.repo)[0] == MESSAGE
    assert check.results() == ["pass"]


def test_a_tree_changed_since_the_record_runs_once_and_commits(
    bind: Callable[..., GitOpsService], unit_check: Callable[..., CommitCheck], tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    check = unit_check(commands=(count_to(counter),))
    service_ = bind(check)
    write_manifest_file(check.repo, "judged\n")
    check.record_as_another_consumer()
    write_manifest_file(check.repo, "fixed after the judges\n")

    commit(service_, check)

    assert executions(counter) == 2
    assert subjects(check.repo)[0] == MESSAGE
    assert check.results() == ["pass", "pass"]


def test_a_decisive_fail_refuses_without_a_run(
    bind: Callable[..., GitOpsService], unit_check: Callable[..., CommitCheck], tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    check = unit_check(commands=(sh(f"echo run >> {counter}; exit 1"),))
    service_ = bind(check)
    write_manifest_file(check.repo, "first\n")
    check.record_as_another_consumer()
    before = head(check.repo)

    with pytest.raises(VerificationRefusal) as raised:
        commit(service_, check)

    assert raised.value.reason == "failed"
    assert executions(counter) == 1
    assert head(check.repo) == before


def test_unstaged_changes_refuse_naming_the_paths_with_zero_runs(
    bind: Callable[..., GitOpsService], unit_check: Callable[..., CommitCheck], tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    check = unit_check(commands=(count_to(counter),))
    service_ = bind(check)
    write_manifest_file(check.repo, "first\n")
    (check.repo / "helper.txt").write_text("a helper that was present while the gate ran\n", encoding="utf-8")
    (check.repo / "notes").mkdir()
    (check.repo / "notes" / "scratch.txt").write_text("scratch\n", encoding="utf-8")
    before = head(check.repo)

    with pytest.raises(VerificationRefusal) as raised:
        commit(service_, check)

    assert raised.value.reason == "unstaged"
    assert raised.value.paths == ("helper.txt", "notes/scratch.txt")
    assert executions(counter) == 0
    assert head(check.repo) == before
    assert check.key_directories() == []


@pytest.mark.parametrize("earlier_state", [False, True], ids=["one-state", "after-a-change"])
def test_eight_service_callers_and_the_commit_cause_one_run_for_each_state(
    bind: Callable[..., GitOpsService],
    unit_check: Callable[..., CommitCheck],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    earlier_state: bool,
) -> None:
    counter, release = tmp_path / "counter", tmp_path / "release"
    check = unit_check(commands=(sh(f"echo run >> {counter}; {wait_for(release)}"),))
    service_ = bind(check)
    if earlier_state:
        release.touch()
        write_manifest_file(check.repo, "judged\n")
        check.record_as_another_consumer()
        release.unlink()
    runs_before = executions(counter)
    write_manifest_file(check.repo, "the state that is committed\n")
    git(check.repo, "add", MANIFEST)
    # The first caller holds the lock until all nine have reached it, so that they really overlap.
    monkeypatch.setattr(service, "acquire_flock", Arrivals(CALLERS + 1, release).wrap(service.acquire_flock))
    jobs: queue.SimpleQueue[Callable[[], object]] = queue.SimpleQueue()
    for _ in range(CALLERS):
        jobs.put(partial(ensure_record, check.request(), check.store()))
    jobs.put(partial(commit, service_, check))

    run_in_threads(CALLERS + 1, lambda: jobs.get_nowait()())  # noqa: PLW0108

    assert executions(counter) == runs_before + 1
    assert subjects(check.repo)[0] == MESSAGE
    assert sorted(check.results()) == ["pass"] * (2 if earlier_state else 1)


def test_the_retry_after_a_commit_runs_the_tier_once_at_the_second_commit(
    bind: Callable[..., GitOpsService], unit_check: Callable[..., CommitCheck], tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    check = unit_check(commands=(count_to(counter),))
    service_ = bind(check)
    write_manifest_file(check.repo, "first\n")
    commit(service_, check)
    assert executions(counter) == 1

    write_manifest_file(check.repo, "fixed after the pull request failed\n")
    commit(service_, check)

    assert executions(counter) == 2
    assert subjects(check.repo)[:2] == [MESSAGE, MESSAGE]


def second_repository(check: CommitCheck, tmp_path: Path) -> Path:
    """A second repository with the same files and history as the first, which is what a shared record would match."""
    copied = tmp_path / "second-repo"
    shutil.copytree(check.repo, copied, symlinks=True)
    return copied


def test_a_repository_with_verification_off_is_never_asked_and_gets_no_record(
    bind: Callable[..., GitOpsService], make_check: Callable[..., CommitCheck], tmp_path: Path
) -> None:
    on_counter, off_counter = tmp_path / "on", tmp_path / "off"
    config = commit_check_config(
        commands=(count_to(on_counter),),
        repos={
            OTHER_REPO: VerificationRepoConfig(
                enabled=False, tiers={"full": VerificationTierConfig((count_to(off_counter),))}
            )
        },
    )
    first = make_check()
    first = CommitCheck(first.repo, first.workspace, config, name=GIT_REPO)
    second = CommitCheck(second_repository(first, tmp_path), first.workspace, config, name=OTHER_REPO)
    service_ = bind(first)
    for check in (first, second):
        write_manifest_file(check.repo, "the same change\n")

    commit(service_, first)
    commit(service_, second)

    assert executions(on_counter) == 1
    assert executions(off_counter) == 0
    assert len(first.key_directories()) == 1
    assert subjects(second.repo)[0] == MESSAGE
    assert [stored.record.repo for key in first.key_directories() for stored in first.store().read_all(key.name)] == [
        GIT_REPO
    ]


def test_two_repositories_with_verification_on_have_distinct_keys_and_records(
    bind: Callable[..., GitOpsService], make_check: Callable[..., CommitCheck], tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    other = tmp_path / "other"
    config = commit_check_config(
        commands=(count_to(counter),),
        repos={OTHER_REPO: VerificationRepoConfig(tiers={"full": VerificationTierConfig((count_to(other),))})},
    )
    first = make_check()
    first = CommitCheck(first.repo, first.workspace, config, name=GIT_REPO)
    second = CommitCheck(second_repository(first, tmp_path), first.workspace, config, name=OTHER_REPO)
    service_ = bind(first)
    for check in (first, second):
        write_manifest_file(check.repo, "the same change\n")

    commit(service_, first)
    commit(service_, second)

    assert (executions(counter), executions(other)) == (1, 1)
    assert git(first.repo, "rev-parse", "HEAD^{tree}") == git(second.repo, "rev-parse", "HEAD^{tree}")
    keys = first.key_directories()
    assert len(keys) == 2
    repos = sorted(stored.record.repo for key in keys for stored in first.store().read_all(key.name))
    assert repos == sorted([GIT_REPO, OTHER_REPO])


def test_another_units_unstaged_edit_in_a_shared_checkout_refuses_this_commit(
    bind: Callable[..., GitOpsService], unit_check: Callable[..., CommitCheck], tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    check = unit_check(commands=(count_to(counter),))
    service_ = bind(check)
    (check.repo / "README.md").write_text("the other unit's work in progress\n", encoding="utf-8")
    write_manifest_file(check.repo, "this unit's work\n")
    before = head(check.repo)

    with pytest.raises(VerificationRefusal) as raised:
        commit(service_, check)

    assert (raised.value.reason, raised.value.paths) == ("unstaged", ("README.md",))
    assert executions(counter) == 0
    assert head(check.repo) == before


def tiers_by_key(check: CommitCheck) -> dict[str, list[str]]:
    """The tier of every record of every key directory, by the key's directory name."""
    store = check.store()
    return {
        directory.name: [stored.record.tier for stored in store.read_all(directory.name)]
        for directory in check.key_directories()
    }


def test_a_decisive_fast_pass_for_the_tree_does_not_satisfy_the_commit_check_which_runs_the_full_tier_once(
    bind: Callable[..., GitOpsService], unit_check: Callable[..., CommitCheck], tmp_path: Path
) -> None:
    counter, fast_counter = tmp_path / "counter", tmp_path / "fast"
    check = unit_check(commands=(count_to(counter),), fast=[count_to(fast_counter)])
    service_ = bind(check)
    write_manifest_file(check.repo, "first\n")
    outcome = check.serve(check.resolve())
    assert outcome.stored is not None
    fast_key = outcome.key
    fast_record = (check.store().key_dir(fast_key) / "0001.json").read_bytes()
    assert (executions(counter), executions(fast_counter)) == (0, 1)

    commit(service_, check)

    assert (executions(counter), executions(fast_counter)) == (1, 1)
    assert subjects(check.repo)[0] == MESSAGE
    by_key = tiers_by_key(check)
    assert by_key.pop(fast_key) == ["fast"]
    assert list(by_key.values()) == [["full"]]
    assert (check.store().key_dir(fast_key) / "0001.json").read_bytes() == fast_record


def test_a_fast_run_after_a_full_pass_of_the_tree_leaves_the_pass_that_the_commit_check_uses_with_zero_runs(
    bind: Callable[..., GitOpsService], unit_check: Callable[..., CommitCheck], tmp_path: Path
) -> None:
    counter, fast_counter = tmp_path / "counter", tmp_path / "fast"
    check = unit_check(commands=(count_to(counter),), fast=[count_to(fast_counter)])
    service_ = bind(check)
    write_manifest_file(check.repo, "first\n")
    git(check.repo, "add", MANIFEST)
    full_key = check.record_as_another_consumer().record.key

    outcome = check.serve(check.resolve())

    assert outcome.key != full_key
    assert (executions(counter), executions(fast_counter)) == (1, 1)
    commit(service_, check)
    assert (executions(counter), executions(fast_counter)) == (1, 1)
    assert sorted(tier for tiers in tiers_by_key(check).values() for tier in tiers) == ["fast", "full"]


def test_a_record_labelled_fast_in_the_directory_of_the_full_key_is_not_a_pass_and_refuses_without_a_run(
    bind: Callable[..., GitOpsService], unit_check: Callable[..., CommitCheck], tmp_path: Path
) -> None:
    counter = tmp_path / "counter"
    check = unit_check(commands=(count_to(counter),))
    service_ = bind(check)
    write_manifest_file(check.repo, "first\n")
    stored = check.record_as_another_consumer()
    (key_directory,) = check.key_directories()
    (key_directory / "0001.json").unlink()
    check.store().write(key_directory.name, 1, dataclasses.replace(stored.record, tier="fast"))
    before = head(check.repo)

    with pytest.raises(VerificationRefusal) as raised:
        commit(service_, check)

    assert (raised.value.reason, raised.value.key) == ("record", key_directory.name[:VERIFICATION_KEY_DISPLAY_LENGTH])
    assert executions(counter) == 1
    assert head(check.repo) == before
    assert tiers_by_key(check) == {key_directory.name: ["fast"]}
