"""The check before a commit on the push path: ``commit_and_push`` against a bare origin, through an in-process broker.

The branch head at finalize, a standard-mode unit commit and a head that needs no commit are each checked before
anything is committed or pushed, and a refusal leaves the refs of the origin as they were. The scanner is the real
gitleaks at the pin, as in ``test_secret_scan_gate.py``; the declared commands are ``true``, ``false`` and a script
that counts its runs.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from test_integration.conftest import BareOrigin, git, remote_refs
from test_verification.conftest import CommitCheck, commit_check_config, count_to, executions, sh

from devbench import push_broker
from devbench.github import git_ops
from devbench.github.git_ops import GitOpsService
from devbench.verification.commit_check import VerificationRefusal

ALLOWED_REPO = "example-org/git-repo"
BRANCH = "feat/combined"
UNIT_MESSAGE = "commit the unit"
FINALIZE_MESSAGE = "finalize the branch"
MANIFEST = "src/app.py"


@pytest.fixture(autouse=True)
def _broker(bare_origin: BareOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> push_broker.Broker:
    """Run every remote operation in an in-process broker whose remote is the bare origin."""
    broker = push_broker.Broker(
        repos={ALLOWED_REPO: bare_origin.clone},
        token="dummy-token",
        state_home=tmp_path / "state",
        workspace_root=tmp_path / "workspace",
        remote_url=lambda _repo: str(bare_origin.bare),
    )
    monkeypatch.setattr(push_broker, "client", lambda: broker)
    return broker


@pytest.fixture
def on_the_branch(bare_origin: BareOrigin, tmp_path: Path, pinned_scanner: Path) -> Callable[..., CommitCheck]:
    """The clone of the origin on ``BRANCH``, as a :class:`CommitCheck` whose ``full`` tier runs ``commands``."""
    git(bare_origin.clone, "checkout", "-q", "-b", BRANCH)

    def make(commands: tuple[str, ...]) -> CommitCheck:
        return CommitCheck(
            bare_origin.clone, tmp_path / "workspace", commit_check_config(commands=commands), name=ALLOWED_REPO
        )

    return make


@pytest.fixture
def bind(monkeypatch: pytest.MonkeyPatch) -> Callable[[CommitCheck], GitOpsService]:
    def bind_to(check: CommitCheck) -> GitOpsService:
        monkeypatch.setattr(git_ops, "RUNTIME_CONFIG", check.config)
        monkeypatch.setattr(git_ops, "WORKSPACE_ROOT", check.workspace)
        monkeypatch.setattr(git_ops, "BACKLOG_ROOT", check.workspace / "backlog")
        monkeypatch.setattr(git_ops, "BACKLOG_INDEX", check.workspace / "BACKLOG.md")
        return GitOpsService()

    return bind_to


def write_manifest_file(repo: Path, text: str) -> None:
    (repo / MANIFEST).parent.mkdir(parents=True, exist_ok=True)
    (repo / MANIFEST).write_text(text, encoding="utf-8")


def finalize(service: GitOpsService, check: CommitCheck) -> None:
    service.commit_and_push(check.name, check.repo, BRANCH, FINALIZE_MESSAGE, stage_all=True)


def unit_commit(service: GitOpsService, check: CommitCheck) -> None:
    service.commit_and_push(check.name, check.repo, BRANCH, UNIT_MESSAGE, manifest_files=[MANIFEST])


@pytest.mark.integration
class TestTheCheckOnThePushPath:
    def test_a_clean_head_at_finalize_is_a_record_hit_and_the_branch_lands(
        self,
        on_the_branch: Callable[..., CommitCheck],
        bind: Callable[[CommitCheck], GitOpsService],
        bare_origin: BareOrigin,
        tmp_path: Path,
    ) -> None:
        counter = tmp_path / "counter"
        check = on_the_branch((count_to(counter),))
        service = bind(check)
        write_manifest_file(check.repo, "first\n")
        service.commit_local(check.name, check.repo, BRANCH, UNIT_MESSAGE, manifest_files=[MANIFEST])
        assert executions(counter) == 1

        finalize(service, check)

        assert executions(counter) == 1
        assert remote_refs(bare_origin.bare)[f"refs/heads/{BRANCH}"] == git(check.repo, "rev-parse", "HEAD")

    def test_a_dirty_tree_at_finalize_runs_the_tier_once_and_the_batch_commit_and_the_push_land(
        self,
        on_the_branch: Callable[..., CommitCheck],
        bind: Callable[[CommitCheck], GitOpsService],
        bare_origin: BareOrigin,
        tmp_path: Path,
    ) -> None:
        counter = tmp_path / "counter"
        check = on_the_branch((count_to(counter),))
        service = bind(check)
        write_manifest_file(check.repo, "first\n")
        service.commit_local(check.name, check.repo, BRANCH, UNIT_MESSAGE, manifest_files=[MANIFEST])
        (check.repo / "left-over.txt").write_text("not in any unit's commit\n", encoding="utf-8")

        finalize(service, check)

        assert executions(counter) == 2
        assert git(check.repo, "log", "-1", "--format=%s") == FINALIZE_MESSAGE
        assert remote_refs(bare_origin.bare)[f"refs/heads/{BRANCH}"] == git(check.repo, "rev-parse", "HEAD")

    def test_a_fast_pass_for_the_tree_at_finalize_is_not_the_full_tier_which_runs_once_before_the_push(
        self,
        on_the_branch: Callable[..., CommitCheck],
        bind: Callable[[CommitCheck], GitOpsService],
        bare_origin: BareOrigin,
        tmp_path: Path,
    ) -> None:
        counter = tmp_path / "counter"
        check = on_the_branch(("true",)).settings(commands=(count_to(counter),), fast=["true"])
        service = bind(check)
        write_manifest_file(check.repo, "first\n")
        outcome = check.serve(check.resolve())
        assert outcome.stored is not None
        assert (outcome.stored.record.tier, executions(counter)) == ("fast", 0)
        fast_record = check.store().read_all(outcome.key)

        finalize(service, check)

        assert executions(counter) == 1
        assert remote_refs(bare_origin.bare)[f"refs/heads/{BRANCH}"] == git(check.repo, "rev-parse", "HEAD")
        assert check.store().read_all(outcome.key) == fast_record
        tiers = [stored.record.tier for key in check.key_directories() for stored in check.store().read_all(key.name)]
        assert sorted(tiers) == ["fast", "full"]

    def test_a_failing_tier_at_finalize_refuses_and_the_remote_refs_are_unchanged(
        self,
        on_the_branch: Callable[..., CommitCheck],
        bind: Callable[[CommitCheck], GitOpsService],
        bare_origin: BareOrigin,
        tmp_path: Path,
    ) -> None:
        counter = tmp_path / "counter"
        check = on_the_branch((sh(f"echo run >> {counter}; exit 1"),))
        service = bind(check)
        write_manifest_file(check.repo, "first\n")
        refs, head = remote_refs(bare_origin.bare), git(check.repo, "rev-parse", "HEAD")

        with pytest.raises(VerificationRefusal) as raised:
            finalize(service, check)

        assert (raised.value.reason, raised.value.result) == ("failed", "fail")
        assert executions(counter) == 1
        assert remote_refs(bare_origin.bare) == refs
        assert git(check.repo, "rev-parse", "HEAD") == head

    def test_a_standard_mode_unit_commit_with_a_matching_pass_runs_nothing_and_pushes(
        self,
        on_the_branch: Callable[..., CommitCheck],
        bind: Callable[[CommitCheck], GitOpsService],
        bare_origin: BareOrigin,
        tmp_path: Path,
    ) -> None:
        counter = tmp_path / "counter"
        check = on_the_branch((count_to(counter),))
        service = bind(check)
        write_manifest_file(check.repo, "judged and committed\n")
        check.record_as_another_consumer()
        assert executions(counter) == 1

        unit_commit(service, check)

        assert executions(counter) == 1
        assert git(check.repo, "log", "-1", "--format=%s") == UNIT_MESSAGE
        assert remote_refs(bare_origin.bare)[f"refs/heads/{BRANCH}"] == git(check.repo, "rev-parse", "HEAD")

    def test_nothing_to_commit_with_the_origin_current_is_still_checked(
        self,
        on_the_branch: Callable[..., CommitCheck],
        bind: Callable[[CommitCheck], GitOpsService],
        bare_origin: BareOrigin,
        tmp_path: Path,
    ) -> None:
        counter = tmp_path / "counter"
        unchecked = bind(on_the_branch(("true",)))
        check = on_the_branch((sh(f"echo run >> {counter}; exit 1"),))
        write_manifest_file(check.repo, "first\n")
        unit_commit(unchecked, check)
        refs = remote_refs(bare_origin.bare)
        assert refs[f"refs/heads/{BRANCH}"] == git(check.repo, "rev-parse", "HEAD")
        service = bind(check)

        with pytest.raises(VerificationRefusal) as raised:
            finalize(service, check)

        assert (raised.value.reason, raised.value.result) == ("failed", "fail")
        assert executions(counter) == 1
        assert remote_refs(bare_origin.bare) == refs
