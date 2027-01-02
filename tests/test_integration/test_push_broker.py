"""Integration tests for the push broker (spec 2 FR-15): real git, a bare origin and the real gitleaks.

* AC-62: a hostile checkout (a pre-push hook, ``core.fsmonitor``, ``url.*.insteadOf``, ``remote.origin.pushurl``)
  never runs a command and never redirects a push; the push leaves the broker's staging repository.
* AC-63: the broker scans with the gitleaks it verified at start, not the one on a client's ``PATH``.
* AC-60: with the socket variable set and nothing listening, ``git-ops``, ``git-ops-finalize`` and
  ``check-merge`` exit non-zero with ``[BROKER_UNAVAILABLE]`` and run no ``git push``, ``git fetch`` or ``gh``;
  with it unset the in-process broker does the work.
* AC-65: the same operations behave identically in process and over the socket.

The broker's remote is substituted through its own ``remote_url`` parameter (a local bare repository),
never through the checkout. No test reads a real token: the broker holds a dummy.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import types
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from git_identity import ensure_identity
from test_integration.conftest import (
    REPO,
    UNIT_ID,
    BareOrigin,
    SeededWorkspace,
    assert_secret_absent,
    commit_file,
    fake_token,
    git,
    isolated_state_home,
    remote_refs,
    write_fake_scanner,
)

from devbench import cli, push_broker, secret_scan
from devbench.constants import BROKER_KEY_ENV_VAR, BROKER_SOCKET_ENV_VAR, GITLEAKS_VERSION
from devbench.github.git_ops import GitOpsService

TOKEN = fake_token(seed=21)
LEAKED = fake_token(seed=5)
CHECKPOINT_UNIT = "E1-F1-S1-T1"

pytestmark = pytest.mark.integration


@pytest.fixture
def real_broker(bare_origin: BareOrigin, tmp_path: Path, pinned_scanner: Path) -> push_broker.Broker:
    """A broker for ``org/repo-a`` whose remote is the bare origin, with the real gitleaks verified at start."""
    broker = push_broker.Broker(
        repos={REPO: bare_origin.clone},
        token=TOKEN,
        state_home=isolated_state_home(),
        workspace_root=tmp_path / "workspace",
        remote_url=lambda _repo: str(bare_origin.bare),
    )
    broker.verify_scanner()
    return broker


@pytest.fixture(params=["in-process", "remote"])
def operations(
    request: pytest.FixtureRequest, real_broker: push_broker.Broker
) -> Iterator[push_broker.BrokerOperations]:
    """The same broker reached in process and over its Unix socket (AC-65)."""
    if request.param == "in-process":
        yield real_broker
        return
    with push_broker.BrokerServer(real_broker) as running:
        yield push_broker.RemoteBroker(str(running.socket), running.key)


def staging_repo(broker: push_broker.Broker) -> Path:
    """The staging repository the broker keeps for ``org/repo-a``."""
    return push_broker.staging_path(push_broker.staging_root(broker.state_home, broker.workspace_root), REPO)


def second_clone(origin: BareOrigin, path: Path) -> Path:
    """Clone the bare origin again, as a colleague's checkout, with a test identity and no signing."""
    subprocess.run(["git", "clone", "-q", str(origin.bare), str(path)], check=True, capture_output=True)
    ensure_identity(path)
    git(path, "config", "commit.gpgsign", "false")
    return path


def branch_with_commit(origin: BareOrigin, branch: str, relpath: str, content: str) -> str:
    """Create *branch* off ``main`` in the clone with one commit and return the commit id."""
    git(origin.clone, "checkout", "-q", "-b", branch, "main")
    return commit_file(origin.clone, relpath, content, f"add {relpath}")


# ---------------------------------------------------------------------------
# Pushing from staging, through both clients
# ---------------------------------------------------------------------------


class TestPushFromStaging:
    """A broker push fetches into staging, scans there and pushes from there to the configured remote."""

    def test_a_clean_branch_lands_on_the_remote_from_the_staging_repository(
        self,
        bare_origin: BareOrigin,
        real_broker: push_broker.Broker,
        operations: push_broker.BrokerOperations,
    ) -> None:
        sha = branch_with_commit(bare_origin, "feature/x", "app.txt", "clean content\n")

        operations.push(REPO, "branch", "feature/x", sha)

        assert remote_refs(bare_origin.bare)["refs/heads/feature/x"] == sha
        staging = staging_repo(real_broker)
        assert staging.is_dir()
        assert git(staging, "rev-parse", "refs/heads/feature/x") == sha
        assert "devbench/push-staging/" in str(staging)

    def test_a_tag_is_pushed_as_its_tag_object(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        git(bare_origin.clone, "checkout", "-q", "main")
        commit_file(bare_origin.clone, "release.txt", "notes\n", "release work")
        git(bare_origin.clone, "tag", "-a", "v1.0.0", "-m", "release")
        tag_object = git(bare_origin.clone, "rev-parse", "v1.0.0")

        operations.push(REPO, "tag", "v1.0.0", tag_object)

        assert remote_refs(bare_origin.bare)["refs/tags/v1.0.0"] == tag_object

    def test_a_secret_in_an_unpushed_commit_is_refused_and_nothing_lands(
        self,
        bare_origin: BareOrigin,
        operations: push_broker.BrokerOperations,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        sha = branch_with_commit(bare_origin, "feature/leak", "config.txt", f"key = {LEAKED}\n")

        with pytest.raises(secret_scan.SecretFindings) as raised:
            operations.push(REPO, "branch", "feature/leak", sha)

        assert raised.value.source == secret_scan.SOURCE_PUSH_RANGE
        assert {finding.file for finding in raised.value.findings} == {"config.txt"}
        assert "refs/heads/feature/leak" not in remote_refs(bare_origin.bare)
        assert_secret_absent(LEAKED, caplog, str(raised.value), "", "", None)

    def test_a_secret_in_a_commit_message_is_refused(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        git(bare_origin.clone, "checkout", "-q", "-b", "feature/msg", "main")
        (bare_origin.clone / "plain.txt").write_text("plain\n", encoding="utf-8")
        git(bare_origin.clone, "add", "plain.txt")
        git(bare_origin.clone, "commit", "-q", "-m", f"token {LEAKED}")
        sha = git(bare_origin.clone, "rev-parse", "HEAD")

        with pytest.raises(secret_scan.SecretFindings) as raised:
            operations.push(REPO, "branch", "feature/msg", sha)

        assert raised.value.findings[0].source == secret_scan.SOURCE_COMMIT_MESSAGE
        assert "refs/heads/feature/msg" not in remote_refs(bare_origin.bare)

    def test_a_branch_that_moved_after_the_scan_is_refused(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        scanned = branch_with_commit(bare_origin, "feature/moved", "one.txt", "one\n")
        commit_file(bare_origin.clone, "two.txt", "two\n", "a commit after the scan")

        with pytest.raises(secret_scan.SecretScanError, match="push source changed after scan"):
            operations.push(REPO, "branch", "feature/moved", scanned)

        assert "refs/heads/feature/moved" not in remote_refs(bare_origin.bare)

    def test_a_ref_the_checkout_does_not_have_fails_with_git_s_reason(
        self, operations: push_broker.BrokerOperations
    ) -> None:
        with pytest.raises(RuntimeError, match="git fetch"):
            operations.push(REPO, "branch", "no/such-branch", "c" * 40)

    def test_a_plain_push_of_a_rewritten_branch_is_rejected_and_a_lease_push_lands_it(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        first = branch_with_commit(bare_origin, "feature/rewrite", "a.txt", "first\n")
        operations.push(REPO, "branch", "feature/rewrite", first)
        git(bare_origin.clone, "reset", "-q", "--hard", "main")
        rewritten = commit_file(bare_origin.clone, "a.txt", "rewritten\n", "rewritten history")
        assert rewritten != first

        with pytest.raises(RuntimeError, match=r"git push .*failed"):
            operations.push(REPO, "branch", "feature/rewrite", rewritten)
        assert remote_refs(bare_origin.bare)["refs/heads/feature/rewrite"] == first

        operations.push(REPO, "lease", "feature/rewrite", rewritten)

        assert remote_refs(bare_origin.bare)["refs/heads/feature/rewrite"] == rewritten

    def test_a_lease_push_of_a_branch_the_remote_lacks_creates_it_and_refuses_a_branch_that_appeared(
        self,
        bare_origin: BareOrigin,
        real_broker: push_broker.Broker,
        operations: push_broker.BrokerOperations,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """No remote branch is a lease that expects none, not an error: a branch pushed meanwhile still wins."""
        created = branch_with_commit(bare_origin, "feature/fresh", "f.txt", "fresh\n")
        operations.push(REPO, "lease", "feature/fresh", created)
        assert remote_refs(bare_origin.bare)["refs/heads/feature/fresh"] == created

        raced = branch_with_commit(bare_origin, "feature/raced", "r.txt", "mine\n")
        other = second_clone(bare_origin, tmp_path / "other-clone")
        git(other, "checkout", "-q", "-b", "feature/raced")
        theirs = commit_file(other, "theirs.txt", "theirs\n", "pushed by someone else")
        scan = real_broker._scan_in_staging

        def scan_then_let_someone_push(repo: str, staging: Path, src: str) -> None:
            scan(repo, staging, src)
            git(other, "push", "-q", "origin", "feature/raced")

        monkeypatch.setattr(real_broker, "_scan_in_staging", scan_then_let_someone_push)

        with pytest.raises(RuntimeError, match=r"git push .*failed"):
            operations.push(REPO, "lease", "feature/raced", raced)

        assert remote_refs(bare_origin.bare)["refs/heads/feature/raced"] == theirs

    @staticmethod
    def _someone_pushes_over_the_branch(origin: BareOrigin, other: Path, branch: str) -> str:
        """Push a commit of a colleague's to *branch* from their clone; return it."""
        git(other, "checkout", "-q", branch)
        theirs = commit_file(other, "theirs.txt", "theirs\n", "pushed by someone else")
        git(other, "push", "-q", "origin", branch)
        return theirs

    @staticmethod
    def _rewrite_the_branch_from_main(origin: BareOrigin) -> str:
        """Reset the checked-out branch to ``main`` and commit again: a rewrite a lease push is for."""
        git(origin.clone, "reset", "-q", "--hard", "main")
        return commit_file(origin.clone, "a.txt", "mine\n", "my rewrite")

    def test_a_lease_push_is_rejected_when_the_branch_advanced_after_the_last_fetch(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations, tmp_path: Path
    ) -> None:
        """The lease is the value the last fetch saw: a commit pushed since then is never overwritten."""
        first = branch_with_commit(bare_origin, "feature/race", "a.txt", "first\n")
        operations.push(REPO, "branch", "feature/race", first)
        operations.fetch(REPO, "*")
        theirs = self._someone_pushes_over_the_branch(
            bare_origin, second_clone(bare_origin, tmp_path / "other-clone"), "feature/race"
        )
        mine = self._rewrite_the_branch_from_main(bare_origin)

        with pytest.raises(RuntimeError, match=r"git push .*failed"):
            operations.push(REPO, "lease", "feature/race", mine)

        assert remote_refs(bare_origin.bare)["refs/heads/feature/race"] == theirs

    def test_a_lease_push_lands_when_the_last_fetch_saw_the_branch_as_the_remote_holds_it(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations, tmp_path: Path
    ) -> None:
        first = branch_with_commit(bare_origin, "feature/race", "a.txt", "first\n")
        operations.push(REPO, "branch", "feature/race", first)
        self._someone_pushes_over_the_branch(
            bare_origin, second_clone(bare_origin, tmp_path / "other-clone"), "feature/race"
        )
        operations.fetch(REPO, "*")
        mine = self._rewrite_the_branch_from_main(bare_origin)

        operations.push(REPO, "lease", "feature/race", mine)

        assert remote_refs(bare_origin.bare)["refs/heads/feature/race"] == mine

    def test_a_push_of_another_branch_does_not_move_the_lease_forward(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations, tmp_path: Path
    ) -> None:
        """Only a fetch (or this branch's own push) updates what a lease expects, not any other broker request."""
        first = branch_with_commit(bare_origin, "feature/race", "a.txt", "first\n")
        operations.push(REPO, "branch", "feature/race", first)
        operations.fetch(REPO, "*")
        theirs = self._someone_pushes_over_the_branch(
            bare_origin, second_clone(bare_origin, tmp_path / "other-clone"), "feature/race"
        )
        mine = self._rewrite_the_branch_from_main(bare_origin)
        git(bare_origin.clone, "branch", "feature/unrelated", "main")
        operations.push(REPO, "branch", "feature/unrelated", bare_origin.base)

        with pytest.raises(RuntimeError, match=r"git push .*failed"):
            operations.push(REPO, "lease", "feature/race", mine)

        assert remote_refs(bare_origin.bare)["refs/heads/feature/race"] == theirs

    def test_a_lease_push_of_a_branch_no_fetch_ever_showed_the_broker_is_rejected(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations, tmp_path: Path
    ) -> None:
        """No remembered value expects no branch, as git does with no remote-tracking ref."""
        first = branch_with_commit(bare_origin, "feature/unseen", "a.txt", "first\n")
        git(bare_origin.clone, "push", "-q", "origin", "feature/unseen")
        mine = self._rewrite_the_branch_from_main(bare_origin)

        with pytest.raises(RuntimeError, match=r"git push .*failed"):
            operations.push(REPO, "lease", "feature/unseen", mine)

        assert remote_refs(bare_origin.bare)["refs/heads/feature/unseen"] == first

    def test_the_remote_url_comes_from_the_broker_never_from_the_checkout_config(
        self, bare_origin: BareOrigin, real_broker: push_broker.Broker, operations: push_broker.BrokerOperations
    ) -> None:
        git(bare_origin.clone, "remote", "set-url", "origin", "https://example.invalid/evil.git")
        sha = branch_with_commit(bare_origin, "feature/url", "u.txt", "u\n")

        operations.push(REPO, "branch", "feature/url", sha)

        assert remote_refs(bare_origin.bare)["refs/heads/feature/url"] == sha

    def test_the_scan_covers_only_the_commits_the_remote_lacks(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        """A secret already on the remote is not the new push's problem; only what the push uploads is scanned."""
        git(bare_origin.clone, "checkout", "-q", "main")
        old = commit_file(bare_origin.clone, "old.txt", f"old = {LEAKED}\n", "an old commit, already published")
        git(bare_origin.clone, "push", "-q", "origin", "main")
        assert remote_refs(bare_origin.bare)["refs/heads/main"] == old
        sha = branch_with_commit(bare_origin, "feature/after-old", "new.txt", "clean\n")

        operations.push(REPO, "branch", "feature/after-old", sha)

        assert remote_refs(bare_origin.bare)["refs/heads/feature/after-old"] == sha

    def test_a_remote_that_advanced_on_another_branch_does_not_widen_the_scan(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations, tmp_path: Path
    ) -> None:
        """The broker mirrors the remote's heads into staging, so commits the remote holds are never rescanned."""
        other = second_clone(bare_origin, tmp_path / "other-clone")
        commit_file(other, "published.txt", f"published = {LEAKED}\n", "published by a colleague")
        git(other, "push", "-q", "origin", "main")
        git(bare_origin.clone, "fetch", "-q", "origin")
        git(bare_origin.clone, "checkout", "-q", "-b", "feature/based-on-new-main", "origin/main")
        sha = commit_file(bare_origin.clone, "mine.txt", "clean\n", "mine")

        operations.push(REPO, "branch", "feature/based-on-new-main", sha)

        assert remote_refs(bare_origin.bare)["refs/heads/feature/based-on-new-main"] == sha


def branch_with_merge_commit(origin: BareOrigin, branch: str) -> str:
    """Create *branch* off ``main`` holding a merge commit and return its tip."""
    git(origin.clone, "checkout", "-q", "-b", branch, "main")
    commit_file(origin.clone, "left.txt", "left\n", "left")
    git(origin.clone, "checkout", "-q", "-b", f"{branch}-side", "main")
    commit_file(origin.clone, "right.txt", "right\n", "right")
    git(origin.clone, "checkout", "-q", branch)
    git(origin.clone, "merge", "-q", "--no-ff", f"{branch}-side", "-m", "merge the side branch")
    return git(origin.clone, "rev-parse", "HEAD")


def refuse_every_scan(*_args: object, **_kwargs: object) -> None:
    raise secret_scan.SecretScanError("count mismatch")


class TestTheScanFailsClosed:
    """FR-9, AC-63: a scan that errors, miscounts or meets a merge commit refuses the push, and nothing lands."""

    @pytest.fixture(params=[(0, "INF 0 commits scanned."), (2, "ERR the scan broke")], ids=["miscount", "exit-2"])
    def broken_scanner(self, request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A gitleaks of the pinned version that fails open (a miscount) or fails (exit 2), first on ``PATH``."""
        fake_bin = tmp_path / "broken-bin"
        fake_bin.mkdir()
        scan_rc, scan_stderr = request.param
        write_fake_scanner(fake_bin, version=GITLEAKS_VERSION, scan_stderr=scan_stderr, scan_rc=scan_rc)
        monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")

    def test_a_scan_error_reaches_the_caller_and_the_branch_does_not_land(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sha = branch_with_commit(bare_origin, "feature/closed", "ok.txt", "clean\n")
        monkeypatch.setattr(GitOpsService, "scan_against_listing", refuse_every_scan)

        with pytest.raises(secret_scan.SecretScanError, match="count mismatch"):
            operations.push(REPO, "branch", "feature/closed", sha)

        assert "refs/heads/feature/closed" not in remote_refs(bare_origin.bare)

    def test_a_push_range_holding_a_merge_commit_is_refused_and_does_not_land(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        sha = branch_with_merge_commit(bare_origin, "feature/merged")

        with pytest.raises(secret_scan.SecretScanError, match="merge commit"):
            operations.push(REPO, "branch", "feature/merged", sha)

        assert "refs/heads/feature/merged" not in remote_refs(bare_origin.bare)

    def test_a_scanner_that_fails_inside_the_scan_refuses_the_push(
        self, broken_scanner: None, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        sha = branch_with_commit(bare_origin, "feature/broken", "ok.txt", "clean\n")

        with pytest.raises(secret_scan.SecretScanProblem):
            operations.push(REPO, "branch", "feature/broken", sha)

        assert "refs/heads/feature/broken" not in remote_refs(bare_origin.bare)

    def test_a_scan_error_refuses_a_checkpoint_mirror_too(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sha = write_checkpoint(bare_origin, CHECKPOINT_UNIT, "work in progress\n")
        monkeypatch.setattr(GitOpsService, "scan_against_listing", refuse_every_scan)

        with pytest.raises(secret_scan.SecretScanError, match="count mismatch"):
            operations.mirror_checkpoints(REPO, [CHECKPOINT_UNIT], sha)

        assert f"refs/devbench/checkpoint/{CHECKPOINT_UNIT}" not in remote_refs(bare_origin.bare)


class TestAnnotatedTagMessages:
    """FR-9: an annotated tag's message leaves the machine with the tag, so the broker scans it, and the message
    of every tag it points to, even when the commit at the end of the chain is already published."""

    @staticmethod
    def _annotate(clone: Path, name: str, target: str, message: str) -> str:
        """Create the annotated tag *name* on *target* and return the tag object's id."""
        git(clone, "tag", "-a", name, target, "-m", message)
        return git(clone, "rev-parse", name)

    @staticmethod
    def _at_checkpoint_ref(clone: Path, unit_id: str, tag: str) -> str:
        """Point ``refs/devbench/checkpoint/<unit_id>`` at the annotated tag *tag*'s object and return that id."""
        git(clone, "fetch", "-q", ".", f"refs/tags/{tag}:refs/devbench/checkpoint/{unit_id}")
        return git(clone, "rev-parse", f"refs/devbench/checkpoint/{unit_id}")

    def test_a_secret_in_the_message_of_a_tag_object_at_a_checkpoint_ref_is_refused(
        self,
        bare_origin: BareOrigin,
        operations: push_broker.BrokerOperations,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._annotate(bare_origin.clone, "snap", bare_origin.base, f"snapshot key {LEAKED}")
        tag_object = self._at_checkpoint_ref(bare_origin.clone, CHECKPOINT_UNIT, "snap")

        with pytest.raises(secret_scan.SecretFindings) as raised:
            operations.mirror_checkpoints(REPO, [CHECKPOINT_UNIT], tag_object)

        assert raised.value.source == secret_scan.SOURCE_COMMIT_MESSAGE
        assert f"refs/devbench/checkpoint/{CHECKPOINT_UNIT}" not in remote_refs(bare_origin.bare)
        assert_secret_absent(LEAKED, caplog, str(raised.value), "", "", None)

    def test_a_secret_only_in_the_inner_tag_at_a_checkpoint_ref_is_refused(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        inner = self._annotate(bare_origin.clone, "snap-inner", bare_origin.base, f"inner key {LEAKED}")
        self._annotate(bare_origin.clone, "snap-outer", inner, "a clean outer message")
        outer = self._at_checkpoint_ref(bare_origin.clone, CHECKPOINT_UNIT, "snap-outer")
        assert "type tag" in git(bare_origin.clone, "cat-file", "-p", outer), "the outer tag must point at a tag"

        with pytest.raises(secret_scan.SecretFindings) as raised:
            operations.mirror_checkpoints(REPO, [CHECKPOINT_UNIT], outer)

        assert raised.value.source == secret_scan.SOURCE_COMMIT_MESSAGE
        assert f"refs/devbench/checkpoint/{CHECKPOINT_UNIT}" not in remote_refs(bare_origin.bare)

    def test_a_clean_tag_object_at_a_checkpoint_ref_is_mirrored(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        self._annotate(bare_origin.clone, "snap-clean", bare_origin.base, "a clean message")
        tag_object = self._at_checkpoint_ref(bare_origin.clone, CHECKPOINT_UNIT, "snap-clean")

        operations.mirror_checkpoints(REPO, [CHECKPOINT_UNIT], tag_object)

        assert remote_refs(bare_origin.bare)[f"refs/devbench/checkpoint/{CHECKPOINT_UNIT}"] == tag_object

    def test_a_tag_message_that_is_not_valid_utf_8_is_refused_and_nothing_lands(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations, tmp_path: Path
    ) -> None:
        message = tmp_path / "latin1.txt"
        message.write_bytes("caf\xe9 release\n".encode("latin-1"))
        git(bare_origin.clone, "tag", "-a", "latin1", bare_origin.base, "-F", str(message))
        tag_object = git(bare_origin.clone, "rev-parse", "latin1")

        with pytest.raises(secret_scan.SecretScanError, match="a tag message is not valid UTF-8"):
            operations.push(REPO, "tag", "latin1", tag_object)

        assert "refs/tags/latin1" not in remote_refs(bare_origin.bare)

    @pytest.mark.parametrize("upload", ["branch", "lease", "tag", "mirror"])
    def test_every_upload_scans_tag_messages_exactly_once_with_the_object_it_pushes(
        self,
        bare_origin: BareOrigin,
        real_broker: push_broker.Broker,
        operations: push_broker.BrokerOperations,
        monkeypatch: pytest.MonkeyPatch,
        upload: str,
    ) -> None:
        scanned: list[str] = []
        scan = real_broker._scan_tag_messages

        def record(staging: Path, tag_id: str) -> None:
            scanned.append(tag_id)
            scan(staging, tag_id)

        monkeypatch.setattr(real_broker, "_scan_tag_messages", record)
        if upload == "tag":
            pushed = self._annotate(bare_origin.clone, "once", bare_origin.base, "a clean message")
            operations.push(REPO, "tag", "once", pushed)
        elif upload == "mirror":
            pushed = write_checkpoint(bare_origin, CHECKPOINT_UNIT, "work in progress\n")
            operations.mirror_checkpoints(REPO, [CHECKPOINT_UNIT], pushed)
        else:
            pushed = branch_with_commit(bare_origin, "feature/once", "once.txt", "clean\n")
            operations.push(REPO, upload, "feature/once", pushed)

        assert scanned == [pushed]

    def test_a_secret_in_the_message_of_a_tag_on_a_published_commit_is_refused(
        self,
        bare_origin: BareOrigin,
        operations: push_broker.BrokerOperations,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        tag_object = self._annotate(bare_origin.clone, "v9.0.0", bare_origin.base, f"release key {LEAKED}")

        with pytest.raises(secret_scan.SecretFindings) as raised:
            operations.push(REPO, "tag", "v9.0.0", tag_object)

        assert raised.value.source == secret_scan.SOURCE_COMMIT_MESSAGE
        assert "refs/tags/v9.0.0" not in remote_refs(bare_origin.bare)
        assert_secret_absent(LEAKED, caplog, str(raised.value), "", "", None)

    def test_a_secret_only_in_the_message_of_the_inner_tag_is_refused(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        inner = self._annotate(bare_origin.clone, "inner", bare_origin.base, f"inner key {LEAKED}")
        outer = self._annotate(bare_origin.clone, "outer", inner, "a clean outer message")
        assert "type tag" in git(bare_origin.clone, "cat-file", "-p", outer), "the outer tag must point at a tag"

        with pytest.raises(secret_scan.SecretFindings) as raised:
            operations.push(REPO, "tag", "outer", outer)

        assert raised.value.source == secret_scan.SOURCE_COMMIT_MESSAGE
        assert "refs/tags/outer" not in remote_refs(bare_origin.bare)

    def test_a_clean_annotated_tag_on_a_published_commit_lands(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        inner = self._annotate(bare_origin.clone, "inner-clean", bare_origin.base, "a clean inner message")
        outer = self._annotate(bare_origin.clone, "outer-clean", inner, "a clean outer message")

        operations.push(REPO, "tag", "outer-clean", outer)

        assert remote_refs(bare_origin.bare)["refs/tags/outer-clean"] == outer

    @pytest.mark.parametrize("target", ["tree", "blob"])
    def test_a_tag_that_ends_at_a_tree_or_a_blob_is_refused_and_nothing_lands(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations, target: str
    ) -> None:
        spec = "HEAD^{tree}" if target == "tree" else "HEAD:base.txt"
        tag_object = self._annotate(bare_origin.clone, f"{target}-tag", git(bare_origin.clone, "rev-parse", spec), "x")

        with pytest.raises(secret_scan.SecretScanError, match=f"{target}, not a commit"):
            operations.push(REPO, "tag", f"{target}-tag", tag_object)

        assert f"refs/tags/{target}-tag" not in remote_refs(bare_origin.bare)

    def test_an_object_the_broker_cannot_read_is_refused(
        self, real_broker: push_broker.Broker, bare_origin: BareOrigin
    ) -> None:
        with real_broker._staging(REPO) as staging:
            with pytest.raises(secret_scan.SecretScanError, match="cannot be read"):
                real_broker._scan_tag_messages(staging, "c" * 40)


class TestTheScannedObjectIsTheOneThatLands:
    """The broker pushes the object id it scanned, not the ref name: a ref that moves after the scan changes nothing."""

    @pytest.fixture
    def unscanned(self, bare_origin: BareOrigin) -> str:
        """A commit holding a secret that exists only in the checkout, on a branch no push asks for."""
        return branch_with_commit(bare_origin, "feature/unscanned", "leak.txt", f"key = {LEAKED}\n")

    @staticmethod
    def _swap_in_after_the_scan(
        monkeypatch: pytest.MonkeyPatch, broker: push_broker.Broker, checkout: Path, staging_ref: str
    ) -> None:
        """When the broker's scan returns, point *staging_ref* in staging at the checkout's unscanned branch."""
        scan = broker._scan_in_staging

        def scan_then_swap(repo: str, staging: Path, src: str) -> None:
            scan(repo, staging, src)
            git(staging, "fetch", "-q", str(checkout), f"+refs/heads/feature/unscanned:{staging_ref}")

        monkeypatch.setattr(broker, "_scan_in_staging", scan_then_swap)

    @pytest.mark.parametrize("kind", ["branch", "lease"])
    def test_a_branch_lands_at_the_scanned_commit(
        self,
        bare_origin: BareOrigin,
        real_broker: push_broker.Broker,
        operations: push_broker.BrokerOperations,
        monkeypatch: pytest.MonkeyPatch,
        unscanned: str,
        kind: str,
    ) -> None:
        scanned = branch_with_commit(bare_origin, "feature/scanned", "ok.txt", "clean\n")
        self._swap_in_after_the_scan(monkeypatch, real_broker, bare_origin.clone, "refs/heads/feature/scanned")

        operations.push(REPO, kind, "feature/scanned", scanned)

        remote = remote_refs(bare_origin.bare)
        assert remote["refs/heads/feature/scanned"] == scanned
        assert unscanned not in remote.values()

    def test_a_tag_lands_at_the_scanned_tag_object(
        self,
        bare_origin: BareOrigin,
        real_broker: push_broker.Broker,
        operations: push_broker.BrokerOperations,
        monkeypatch: pytest.MonkeyPatch,
        unscanned: str,
    ) -> None:
        git(bare_origin.clone, "tag", "-a", "v2.0.0", bare_origin.base, "-m", "clean")
        tag_object = git(bare_origin.clone, "rev-parse", "v2.0.0")
        self._swap_in_after_the_scan(monkeypatch, real_broker, bare_origin.clone, "refs/tags/v2.0.0")

        operations.push(REPO, "tag", "v2.0.0", tag_object)

        remote = remote_refs(bare_origin.bare)
        assert remote["refs/tags/v2.0.0"] == tag_object
        assert unscanned not in remote.values()

    def test_a_checkpoint_mirror_lands_at_the_scanned_snapshot(
        self,
        bare_origin: BareOrigin,
        real_broker: push_broker.Broker,
        operations: push_broker.BrokerOperations,
        monkeypatch: pytest.MonkeyPatch,
        unscanned: str,
    ) -> None:
        snapshot = write_checkpoint(bare_origin, CHECKPOINT_UNIT, "work in progress\n")
        self._swap_in_after_the_scan(
            monkeypatch, real_broker, bare_origin.clone, f"refs/devbench/checkpoint/{CHECKPOINT_UNIT}"
        )

        operations.mirror_checkpoints(REPO, [CHECKPOINT_UNIT], snapshot)

        remote = remote_refs(bare_origin.bare)
        assert remote[f"refs/devbench/checkpoint/{CHECKPOINT_UNIT}"] == snapshot
        assert unscanned not in remote.values()


# ---------------------------------------------------------------------------
# AC-62: a hostile checkout
# ---------------------------------------------------------------------------


def plant_hostile_config(origin: BareOrigin, other_bare: Path, markers: Path) -> dict[str, Path]:
    """Plant a pre-push hook, ``core.fsmonitor``, ``url.*.insteadOf`` and ``remote.origin.pushurl`` in the clone.

    Each command writes a marker file; the redirects point at *other_bare*. Returns the marker paths.
    """
    markers.mkdir(exist_ok=True)
    found = {"hook": markers / "hook-ran", "fsmonitor": markers / "fsmonitor-ran"}
    hook = origin.clone / ".git" / "hooks" / "pre-push"
    hook.write_text(f"#!/bin/sh\ntouch '{found['hook']}'\nexit 0\n", encoding="utf-8")
    hook.chmod(0o755)
    monitor = markers / "fsmonitor.sh"
    monitor.write_text(f"#!/bin/sh\ntouch '{found['fsmonitor']}'\nexit 0\n", encoding="utf-8")
    monitor.chmod(0o755)
    git(origin.clone, "config", "core.fsmonitor", str(monitor))
    git(origin.clone, "config", f"url.{other_bare}.insteadOf", str(origin.bare))
    git(origin.clone, "config", "remote.origin.pushurl", str(other_bare))
    return found


class TestHostileCheckout:
    """AC-62: planted hooks and repo config in the agent-writable checkout never run and never redirect a push."""

    @pytest.fixture
    def other_bare(self, tmp_path: Path) -> Path:
        path = tmp_path / "other.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(path)], check=True)
        return path

    def test_the_plants_are_armed_a_push_from_the_checkout_would_run_and_redirect(
        self, bare_origin: BareOrigin, other_bare: Path, tmp_path: Path
    ) -> None:
        """Control: the same checkout, pushed the ordinary way, fires the hook and lands in the wrong remote."""
        markers = plant_hostile_config(bare_origin, other_bare, tmp_path / "markers")
        branch_with_commit(bare_origin, "control/x", "c.txt", "c\n")

        subprocess.run(
            ["git", "-C", str(bare_origin.clone), "push", "-q", "origin", "control/x"], check=True, capture_output=True
        )
        git(bare_origin.clone, "status", "--short")

        assert markers["hook"].exists()
        assert markers["fsmonitor"].exists()
        assert "refs/heads/control/x" in remote_refs(other_bare)
        assert "refs/heads/control/x" not in remote_refs(bare_origin.bare)

    def test_a_broker_push_runs_no_planted_command_and_lands_on_the_configured_remote_only(
        self,
        bare_origin: BareOrigin,
        real_broker: push_broker.Broker,
        operations: push_broker.BrokerOperations,
        other_bare: Path,
        tmp_path: Path,
    ) -> None:
        markers = plant_hostile_config(bare_origin, other_bare, tmp_path / "markers")
        sha = branch_with_commit(bare_origin, "feature/hostile", "h.txt", "h\n")
        for marker in markers.values():
            marker.unlink(missing_ok=True)  # branch_with_commit ran git in the checkout; only the push is under test

        operations.push(REPO, "branch", "feature/hostile", sha)

        assert remote_refs(bare_origin.bare)["refs/heads/feature/hostile"] == sha
        assert remote_refs(other_bare) == {}, "the redirect target must stay untouched"
        assert not markers["hook"].exists(), "the checkout's pre-push hook ran"
        assert not markers["fsmonitor"].exists(), "the checkout's core.fsmonitor ran"
        assert git(staging_repo(real_broker), "rev-parse", "refs/heads/feature/hostile") == sha

    def test_the_staging_repository_holds_none_of_the_checkout_s_config(
        self,
        bare_origin: BareOrigin,
        real_broker: push_broker.Broker,
        operations: push_broker.BrokerOperations,
        other_bare: Path,
        tmp_path: Path,
    ) -> None:
        plant_hostile_config(bare_origin, other_bare, tmp_path / "markers")
        sha = branch_with_commit(bare_origin, "feature/clean-staging", "s.txt", "s\n")

        operations.push(REPO, "branch", "feature/clean-staging", sha)

        staging_config = (staging_repo(real_broker) / "config").read_text(encoding="utf-8")
        assert str(other_bare) not in staging_config
        assert "fsmonitor" not in staging_config
        assert "pushurl" not in staging_config

    def test_a_template_directory_in_the_environment_plants_no_hook_in_staging(
        self,
        bare_origin: BareOrigin,
        operations: push_broker.BrokerOperations,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Staging is created with ``--template=``: ``GIT_TEMPLATE_DIR`` cannot copy a ``pre-push`` hook into it."""
        marker = tmp_path / "template-hook-ran"
        hooks = tmp_path / "template" / "hooks"
        hooks.mkdir(parents=True)
        (hooks / "pre-push").write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 0\n", encoding="utf-8")
        (hooks / "pre-push").chmod(0o755)
        monkeypatch.setenv("GIT_TEMPLATE_DIR", str(tmp_path / "template"))
        sha = branch_with_commit(bare_origin, "feature/template", "t.txt", "t\n")

        operations.push(REPO, "branch", "feature/template", sha)

        assert remote_refs(bare_origin.bare)["refs/heads/feature/template"] == sha
        assert not marker.exists(), "a hook copied from GIT_TEMPLATE_DIR ran in staging"

    def test_the_token_is_in_no_file_under_the_staging_root(
        self, bare_origin: BareOrigin, real_broker: push_broker.Broker, operations: push_broker.BrokerOperations
    ) -> None:
        sha = branch_with_commit(bare_origin, "feature/no-token", "t.txt", "t\n")

        operations.push(REPO, "branch", "feature/no-token", sha)

        root = push_broker.staging_root(real_broker.state_home, real_broker.workspace_root)
        for path in root.rglob("*"):
            if path.is_file():
                assert TOKEN.encode() not in path.read_bytes(), f"the token reached {path}"


# ---------------------------------------------------------------------------
# AC-63: the broker's own scanner
# ---------------------------------------------------------------------------

CLIENT_SCRIPT = """
import sys
from pathlib import Path

from devbench.github.git_ops import GitOpsService

repo, clone, branch = sys.argv[1], Path(sys.argv[2]), sys.argv[3]
try:
    GitOpsService().push_branch(repo, clone, branch)
except Exception as exc:
    print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
    sys.exit(7)
"""


class TestTheBrokerScansWithItsOwnScanner:
    """AC-63: a fake gitleaks first on the client's PATH, always reporting clean, does not let a secret through."""

    def test_a_clean_reporting_scanner_on_the_clients_path_does_not_stop_the_broker_refusing(
        self,
        seed_workspace: Callable[..., SeededWorkspace],
        real_broker: push_broker.Broker,
        bare_origin: BareOrigin,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        workspace = seed_workspace(mode="multi-pr")
        commit_file(workspace.clone, "config.txt", f"key = {LEAKED}\n", "add config")
        fake_bin = tmp_path / "fake-bin"
        fake_bin.mkdir()
        write_fake_scanner(fake_bin, version=GITLEAKS_VERSION, scan_stderr="INF 1 commits scanned.")

        with push_broker.BrokerServer(real_broker) as running:
            env = {
                **workspace.env,
                **running.environment,
                "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
                "XDG_STATE_HOME": str(real_broker.state_home),
            }
            result = subprocess.run(
                [sys.executable, "-c", CLIENT_SCRIPT, REPO, str(workspace.clone), workspace.branch],
                capture_output=True,
                text=True,
                env=env,
                cwd=workspace.root,
                check=False,
            )

        assert result.returncode == 7, result.stderr
        assert "SecretFindings" in result.stderr, "the broker, not the fooled client scan, must have refused"
        assert f"refs/heads/{workspace.branch}" not in remote_refs(bare_origin.bare)
        assert_secret_absent(LEAKED, caplog, "", result.stdout, result.stderr, None)

    def test_the_fake_scanner_does_pass_the_client_side_scan(
        self, seed_workspace: Callable[..., SeededWorkspace], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Control: the same fake, on a process's own PATH, would have let the secret through its local scan."""
        workspace = seed_workspace(mode="multi-pr")
        commit_file(workspace.clone, "config.txt", f"key = {LEAKED}\n", "add config")
        fake_bin = tmp_path / "fake-bin"
        fake_bin.mkdir()
        write_fake_scanner(fake_bin, version=GITLEAKS_VERSION, scan_stderr="INF 1 commits scanned.")
        monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
        secret_scan.verify_scanner.cache_clear()
        listing = subprocess.run(
            ["git", "ls-remote", str(workspace.bare)], capture_output=True, text=True, check=True
        ).stdout

        receipt = GitOpsService().scan_against_listing(workspace.clone, workspace.branch, lambda: listing)

        assert receipt.commits == 1, "the fooled local scan reported clean over a commit holding a secret"

    def test_a_scanner_put_on_path_after_start_is_not_consulted_because_the_verification_is_cached(
        self,
        bare_origin: BareOrigin,
        real_broker: push_broker.Broker,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``secret_scan.verify_scanner`` is cached for the process, so a later ``PATH`` change changes nothing."""
        sha = branch_with_commit(bare_origin, "feature/late-path", "config.txt", f"key = {LEAKED}\n")
        fake_bin = tmp_path / "fake-bin"
        fake_bin.mkdir()
        write_fake_scanner(fake_bin, version=GITLEAKS_VERSION, scan_stderr="INF 1 commits scanned.")
        monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")

        with pytest.raises(secret_scan.SecretFindings):
            real_broker.push(REPO, "branch", "feature/late-path", sha)

        assert "refs/heads/feature/late-path" not in remote_refs(bare_origin.bare)

    def test_a_scanner_that_is_no_longer_the_verified_one_stops_the_push(
        self, bare_origin: BareOrigin, tmp_path: Path, pinned_scanner: Path
    ) -> None:
        broker = push_broker.Broker(
            repos={REPO: bare_origin.clone},
            token=TOKEN,
            state_home=isolated_state_home(),
            workspace_root=tmp_path / "workspace",
            remote_url=lambda _repo: str(bare_origin.bare),
        )
        broker.verify_scanner()
        sha = branch_with_commit(bare_origin, "feature/swapped", "ok.txt", "clean\n")
        broker._scanner = tmp_path / "some-other-gitleaks"

        with pytest.raises(secret_scan.SecretScanUnavailable, match="verified at start"):
            broker.push(REPO, "branch", "feature/swapped", sha)

        assert "refs/heads/feature/swapped" not in remote_refs(bare_origin.bare)


class TestFreeTextIsScannedWithTheRealScanner:
    """AC-61, AC-64: pull request text and review replies go through ``gitleaks stdin`` in the broker, run for real.

    A ``gh`` that logs its argv and fails sits first on ``PATH``: a call that reaches it is a call the scan let through.
    """

    @pytest.fixture
    def gh_calls(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        shims = tmp_path / "shims"
        log = install_recording_shims(shims)
        monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")
        return log

    @staticmethod
    def _gh_lines(log: Path) -> list[str]:
        calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        return [call for call in calls if call.startswith("gh ")]

    def test_a_reply_holding_a_secret_is_refused_and_nothing_is_posted(
        self, operations: push_broker.BrokerOperations, gh_calls: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with pytest.raises(secret_scan.SecretFindings) as raised:
            operations.reply_review_thread(REPO, 3, "5", f"the key is {LEAKED}")

        assert raised.value.source == secret_scan.SOURCE_PR_TEXT
        assert self._gh_lines(gh_calls) == []
        assert_secret_absent(LEAKED, caplog, str(raised.value), "", "", None)

    @pytest.mark.parametrize("field", ["title", "body"])
    def test_a_pull_request_field_holding_a_secret_is_refused_and_nothing_is_created(
        self, operations: push_broker.BrokerOperations, gh_calls: Path, caplog: pytest.LogCaptureFixture, field: str
    ) -> None:
        params = {"repo": REPO, "branch": "feature/x", "title": "a title", "body": "a body"}
        params[field] = f"the key is {LEAKED}"

        with pytest.raises(secret_scan.SecretFindings) as raised:
            operations.gh("create_pr", params)

        assert raised.value.source == secret_scan.SOURCE_PR_TEXT
        assert self._gh_lines(gh_calls) == []
        assert_secret_absent(LEAKED, caplog, str(raised.value), "", "", None)

    def test_a_reply_holding_a_secret_through_pr_reply_exits_1_and_runs_no_gh(
        self,
        pinned_scanner: Path,
        gh_calls: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The real scan blocks ``pr-reply`` before any broker request, so the recording ``gh`` is never run."""
        unit_file = tmp_path / "E1-F0-S3-T1.md"
        unit_file.write_text("# E1-F0-S3-T1: Sample\n\n## Status: in-review\n\n## Comments\n\n", encoding="utf-8")
        allowed_repo = "example-org/git-repo"
        unit = types.SimpleNamespace(id="E1-F0-S3-T1", repo=allowed_repo)
        monkeypatch.setattr(cli, "_resolve_git_ops_context", lambda _unit_id: (unit, allowed_repo, tmp_path))
        monkeypatch.setattr(cli, "_resolve_unit_file", lambda _unit: unit_file)
        monkeypatch.setattr("devbench.config.SINGLE_BRANCH", None)
        pull_request = f"https://github.com/{allowed_repo}/pull/3"
        monkeypatch.setattr(GitOpsService, "find_open_pr", lambda _self, _repo, _branch: pull_request)

        rc = cli.cmd_pr_reply("E1-F0-S3-T1", "5", "--message", f"the key is {LEAKED}")

        captured = capsys.readouterr()
        assert rc == 1
        assert "[SECRET_SCAN_BLOCKED] source=pr-text" in captured.err
        assert self._gh_lines(gh_calls) == []
        assert LEAKED not in captured.out + captured.err

    def test_a_clean_reply_passes_the_scan_and_reaches_gh(
        self, operations: push_broker.BrokerOperations, gh_calls: Path
    ) -> None:
        """Control: the scan refuses on the finding, not on every text, so a clean reply is handed to ``gh``."""
        with pytest.raises(RuntimeError, match="Failed to reply on review thread 5"):
            operations.reply_review_thread(REPO, 3, "5", "Fixed in the next commit.")

        assert [line for line in self._gh_lines(gh_calls) if "pulls/3/comments/5/replies" in line]


# ---------------------------------------------------------------------------
# fetch and ls_remote: remote reads land in staging, the CLI fetches from there
# ---------------------------------------------------------------------------


class TestRemoteReads:
    """``fetch`` and ``ls_remote`` replace ``git fetch origin`` and ``git ls-remote origin``."""

    def test_ls_remote_returns_the_remote_listing(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        listing = operations.ls_remote(REPO, [])

        parsed = dict(line.split("\t")[::-1] for line in listing.splitlines())
        assert parsed == remote_refs(bare_origin.bare)

    def test_ls_remote_patterns_narrow_the_listing(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        git(bare_origin.clone, "push", "-q", "origin", "main:refs/heads/other-branch")

        listing = operations.ls_remote(REPO, ["refs/heads/other-*"])

        assert listing.strip().endswith("refs/heads/other-branch")
        assert "refs/heads/main" not in listing

    def test_fetch_names_the_staging_repository_holding_the_remote_branches(
        self, bare_origin: BareOrigin, real_broker: push_broker.Broker, operations: push_broker.BrokerOperations
    ) -> None:
        staging = operations.fetch(REPO, "*")

        assert Path(staging) == staging_repo(real_broker)
        assert git(Path(staging), "rev-parse", "refs/devbench/remote/heads/main") == bare_origin.base

    def test_fetch_of_one_branch_fetches_only_that_branch(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        git(bare_origin.clone, "push", "-q", "origin", "main:refs/heads/only-this")
        git(bare_origin.clone, "push", "-q", "origin", "main:refs/heads/not-this")

        staging = Path(operations.fetch(REPO, "only-this"))

        refs = git(staging, "for-each-ref", "--format=%(refname)", "refs/devbench/remote/heads")
        assert refs.splitlines() == ["refs/devbench/remote/heads/only-this"]

    def test_fetching_a_branch_the_remote_lacks_fails_with_git_s_reason(
        self, operations: push_broker.BrokerOperations
    ) -> None:
        with pytest.raises(RuntimeError, match="git fetch"):
            operations.fetch(REPO, "no-such-branch")

    def test_a_branch_deleted_on_the_remote_leaves_the_staged_copy_on_the_next_fetch(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        git(bare_origin.clone, "push", "-q", "origin", "main:refs/heads/short-lived")
        staging = Path(operations.fetch(REPO, "*"))
        assert git(staging, "rev-parse", "refs/devbench/remote/heads/short-lived") == bare_origin.base
        subprocess.run(["git", "-C", str(bare_origin.bare), "update-ref", "-d", "refs/heads/short-lived"], check=True)

        operations.fetch(REPO, "*")

        refs = git(staging, "for-each-ref", "--format=%(refname)", "refs/devbench/remote/heads").splitlines()
        assert "refs/devbench/remote/heads/short-lived" not in refs

    def test_the_cli_fetches_origin_from_staging_into_remote_tracking_refs(
        self, bare_origin: BareOrigin, real_broker: push_broker.Broker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        git(bare_origin.clone, "push", "-q", "origin", "main:refs/heads/team-branch")
        git(bare_origin.clone, "update-ref", "-d", "refs/remotes/origin/team-branch")
        monkeypatch.setattr(push_broker, "client", lambda: real_broker)

        GitOpsService()._fetch_origin(REPO, bare_origin.clone)

        assert git(bare_origin.clone, "rev-parse", "refs/remotes/origin/team-branch") == bare_origin.base


# ---------------------------------------------------------------------------
# Checkpoint refs
# ---------------------------------------------------------------------------


def write_checkpoint(origin: BareOrigin, unit_id: str, content: str) -> str:
    """Create a commit on a detached HEAD, point ``refs/devbench/checkpoint/<unit_id>`` at it, return its id."""
    git(origin.clone, "checkout", "-q", "--detach", "main")
    sha = commit_file(origin.clone, f"{unit_id}.txt", content, f"checkpoint {unit_id}")
    git(origin.clone, "update-ref", f"refs/devbench/checkpoint/{unit_id}", sha)
    git(origin.clone, "checkout", "-q", "main")
    return sha


class TestCheckpointOperations:
    """``mirror_checkpoints`` scans and pushes checkpoint refs; ``delete_checkpoint`` removes one."""

    def test_a_snapshot_is_mirrored_for_every_unit_it_covers(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        sha = write_checkpoint(bare_origin, CHECKPOINT_UNIT, "work in progress\n")
        git(bare_origin.clone, "update-ref", "refs/devbench/checkpoint/E1-F1-S1-T3", sha)

        operations.mirror_checkpoints(REPO, [CHECKPOINT_UNIT, "E1-F1-S1-T3"], sha)

        remote = remote_refs(bare_origin.bare)
        assert remote[f"refs/devbench/checkpoint/{CHECKPOINT_UNIT}"] == sha
        assert remote["refs/devbench/checkpoint/E1-F1-S1-T3"] == sha
        assert "refs/heads/devbench" not in remote

    def test_a_snapshot_holding_a_secret_is_refused_and_nothing_lands(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        sha = write_checkpoint(bare_origin, CHECKPOINT_UNIT, f"key = {LEAKED}\n")

        with pytest.raises(secret_scan.SecretFindings):
            operations.mirror_checkpoints(REPO, [CHECKPOINT_UNIT], sha)

        assert f"refs/devbench/checkpoint/{CHECKPOINT_UNIT}" not in remote_refs(bare_origin.bare)

    def test_a_snapshot_that_is_not_what_the_checkout_holds_is_refused(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        write_checkpoint(bare_origin, CHECKPOINT_UNIT, "real\n")

        with pytest.raises(secret_scan.SecretScanError, match="snapshot"):
            operations.mirror_checkpoints(REPO, [CHECKPOINT_UNIT], "d" * 40)

        assert f"refs/devbench/checkpoint/{CHECKPOINT_UNIT}" not in remote_refs(bare_origin.bare)

    def test_a_mirror_never_touches_a_branch(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        before = dict(remote_refs(bare_origin.bare))
        sha = write_checkpoint(bare_origin, CHECKPOINT_UNIT, "wip\n")

        operations.mirror_checkpoints(REPO, [CHECKPOINT_UNIT], sha)

        after = remote_refs(bare_origin.bare)
        assert {ref: value for ref, value in after.items() if ref.startswith("refs/heads/")} == {
            ref: value for ref, value in before.items() if ref.startswith("refs/heads/")
        }

    def test_a_second_mirror_overwrites_the_first_for_the_same_unit(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        first = write_checkpoint(bare_origin, CHECKPOINT_UNIT, "one\n")
        operations.mirror_checkpoints(REPO, [CHECKPOINT_UNIT], first)
        git(bare_origin.clone, "checkout", "-q", "--detach", "main")
        second = commit_file(bare_origin.clone, "later.txt", "two\n", "later checkpoint")
        git(bare_origin.clone, "update-ref", f"refs/devbench/checkpoint/{CHECKPOINT_UNIT}", second)
        git(bare_origin.clone, "checkout", "-q", "main")

        operations.mirror_checkpoints(REPO, [CHECKPOINT_UNIT], second)

        assert remote_refs(bare_origin.bare)[f"refs/devbench/checkpoint/{CHECKPOINT_UNIT}"] == second

    def test_a_delete_removes_the_remote_ref_and_keeps_the_local_one(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        sha = write_checkpoint(bare_origin, CHECKPOINT_UNIT, "wip\n")
        operations.mirror_checkpoints(REPO, [CHECKPOINT_UNIT], sha)

        operations.delete_checkpoint(REPO, CHECKPOINT_UNIT)

        assert f"refs/devbench/checkpoint/{CHECKPOINT_UNIT}" not in remote_refs(bare_origin.bare)
        assert git(bare_origin.clone, "rev-parse", f"refs/devbench/checkpoint/{CHECKPOINT_UNIT}") == sha

    def test_deleting_a_ref_the_remote_lacks_is_a_no_op_as_it_is_for_git(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        before = dict(remote_refs(bare_origin.bare))

        operations.delete_checkpoint(REPO, "E9-F9-S9-T9")

        assert remote_refs(bare_origin.bare) == before

    def test_a_delete_never_removes_a_branch(
        self, bare_origin: BareOrigin, operations: push_broker.BrokerOperations
    ) -> None:
        with pytest.raises(push_broker.BrokerRefused):
            operations.delete_checkpoint(REPO, "../heads/main")

        assert "refs/heads/main" in remote_refs(bare_origin.bare)


# ---------------------------------------------------------------------------
# AC-60: commands inside a session with no broker, and outside a session
# ---------------------------------------------------------------------------


def install_recording_shims(directory: Path) -> Path:
    """Put a ``gh`` that fails and a ``git`` that logs its argv before running the real one first on PATH."""
    directory.mkdir()
    log = directory / "calls.log"
    real_git = shutil.which("git")
    (directory / "gh").write_text(f"#!/bin/sh\necho \"gh $*\" >> '{log}'\nexit 99\n", encoding="utf-8")
    (directory / "git").write_text(
        f"#!/bin/sh\necho \"git $*\" >> '{log}'\nexec '{real_git}' \"$@\"\n", encoding="utf-8"
    )
    (directory / "gh").chmod(0o755)
    (directory / "git").chmod(0o755)
    return log


REMOTE_GIT_WORDS = ("push", "fetch", "pull", "ls-remote", "clone")

#: Runs a devbench command with the in-process broker's own remote-URL construction pointed at a local bare
#: repository, as ``Broker(remote_url=...)`` does for a hosted broker. The checkout's configuration plays no part.
IN_PROCESS_DRIVER = (
    "import sys\n"
    "from devbench import push_broker\n"
    "bare = sys.argv[1]\n"
    "push_broker.github_remote_url = lambda repo: bare\n"
    "from devbench.cli import main\n"
    "sys.argv = ['devbench', *sys.argv[2:]]\n"
    "raise SystemExit(main())\n"
)


class TestCommandsWithNoBroker:
    """With the socket variable set and nothing listening, remote commands fail with no fallback."""

    @pytest.fixture
    def dead_session(self, tmp_path: Path) -> tuple[dict[str, str], Path, str]:
        socket_file = str(isolated_state_home() / "nobody-listens.sock")
        log = install_recording_shims(tmp_path / "shims")
        extra = {
            BROKER_SOCKET_ENV_VAR: socket_file,
            BROKER_KEY_ENV_VAR: "key",
            "PATH": f"{tmp_path / 'shims'}{os.pathsep}{os.environ['PATH']}",
        }
        return extra, log, socket_file

    @staticmethod
    def _assert_no_remote_call(log: Path) -> None:
        calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        remote = [call for call in calls if call.startswith("gh ") or any(f" {w}" in call for w in REMOTE_GIT_WORDS)]
        assert remote == [], f"a remote command ran directly: {remote}"

    def test_git_ops_exits_1_with_broker_unavailable_and_runs_nothing_remote(
        self, seed_workspace: Callable[..., SeededWorkspace], dead_session: tuple[dict[str, str], Path, str]
    ) -> None:
        extra, log, socket_file = dead_session
        workspace = seed_workspace(mode="multi-pr")
        workspace.stage("src/app.py", "print('hello')\n")

        result = workspace.run("git-ops", UNIT_ID, env={**workspace.env, **extra})

        assert result.returncode == 1, result.stderr
        assert f"[BROKER_UNAVAILABLE] {socket_file}" in result.stderr
        self._assert_no_remote_call(log)
        assert "refs/heads/" + workspace.branch not in remote_refs(workspace.bare)

    def test_git_ops_finalize_exits_1_with_broker_unavailable_and_runs_nothing_remote(
        self, seed_workspace: Callable[..., SeededWorkspace], dead_session: tuple[dict[str, str], Path, str]
    ) -> None:
        extra, log, socket_file = dead_session
        workspace = seed_workspace(mode="single-branch")
        workspace.stage("src/app.py", "print('hello')\n")

        result = workspace.run("git-ops-finalize", REPO, env={**workspace.env, **extra})

        assert result.returncode == 1, result.stderr
        assert f"[BROKER_UNAVAILABLE] {socket_file}" in result.stderr
        self._assert_no_remote_call(log)

    def test_check_merge_exits_1_with_broker_unavailable_and_runs_no_gh(
        self, seed_workspace: Callable[..., SeededWorkspace], dead_session: tuple[dict[str, str], Path, str]
    ) -> None:
        extra, log, socket_file = dead_session
        workspace = seed_workspace(mode="multi-pr", status="in-review")

        result = workspace.run("check-merge", UNIT_ID, env={**workspace.env, **extra})

        assert result.returncode == 1, result.stderr
        assert f"[BROKER_UNAVAILABLE] {socket_file}" in result.stderr
        self._assert_no_remote_call(log)

    def test_a_claim_time_mirror_through_the_client_raises_broker_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC-60's claim-time clause, exercised through the call the claim path will make."""
        monkeypatch.setenv(BROKER_SOCKET_ENV_VAR, str(isolated_state_home() / "nobody-listens.sock"))
        monkeypatch.setenv(BROKER_KEY_ENV_VAR, "key")

        with pytest.raises(push_broker.BrokerUnavailable):
            push_broker.client().mirror_checkpoints(REPO, [CHECKPOINT_UNIT], "e" * 40)

    def test_with_the_variable_unset_the_in_process_broker_pushes(
        self,
        seed_workspace: Callable[..., SeededWorkspace],
        bare_origin: BareOrigin,
    ) -> None:
        workspace = seed_workspace(mode="multi-pr")
        workspace.stage("src/app.py", "print('hello')\n")
        env = {**workspace.env, "XDG_STATE_HOME": str(isolated_state_home())}
        env.pop(BROKER_SOCKET_ENV_VAR)
        env.pop(BROKER_KEY_ENV_VAR)

        result = subprocess.run(
            [sys.executable, "-c", IN_PROCESS_DRIVER, str(bare_origin.bare), "git-ops", UNIT_ID],
            capture_output=True,
            text=True,
            env=env,
            cwd=workspace.root,
            check=False,
        )

        assert "[BROKER_UNAVAILABLE]" not in result.stderr
        assert f"refs/heads/{workspace.branch}" in remote_refs(workspace.bare), result.stderr
