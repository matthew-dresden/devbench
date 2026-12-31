"""Integration tests for the push that follows a deferred commit (spec 2 FR-1; AC-2, AC-3, AC-6 to AC-8).

``devbench git-ops`` runs as a subprocess in a seeded single-branch workspace (``defer_pr: true``) around a local
bare repository that acts as ``origin``. The real pinned gitleaks scans every push, and the real push broker (hosted
by the seeded workspace, as it is in an agent session) pushes to the bare repository, so every success case here is a
real push and every failure case is a real failure: an origin that moved away, a branch that diverged, a broker
nobody listens to, an origin whose path holds a token. Nothing is scripted. ``TestTheRunHelperIsBounded`` is the one
hermetic class: it replaces ``subprocess.run`` to read the timeout it is given. Every run of the command is bounded by
``SUBPROCESS_TIMEOUT_SECONDS``, so a hung push fails the test instead of hanging the suite. No test waits for real
time or starts a process other than the command under test, git and the scanner.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from git_identity import ensure_identity
from test_integration.conftest import (
    REPO,
    SUBPROCESS_TIMEOUT_SECONDS,
    UNIT_ID,
    SeededWorkspace,
    assert_secret_absent,
    commit_file,
    fake_token,
    git,
    remote_refs,
)

from devbench.constants import (
    BRANCH_PUSHED_TAG,
    BROKER_SOCKET_ENV_VAR,
    DEVBENCH_INLINE_CLEANUP_COMMIT_MESSAGE,
    PUSH_AFTER_COMMIT_FAILED_TAG,
)

APP_FILE = "src/app.py"
OTHER_FILE = "src/other.py"
SECOND_UNIT_ID = "EX-F1-S1-T2"
UNIT_SUBJECT = f"{UNIT_ID}: Sample Task"
SAFE_LOCALLY_TAIL = "The commit is safe locally; the next push or git-ops-finalize carries it."


def _git_ops(
    ws: SeededWorkspace, unit_id: str = UNIT_ID, *, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``git-ops`` for ``unit_id`` in the workspace, bounded by the shared timeout."""
    return ws.run("git-ops", unit_id, env=env, timeout=SUBPROCESS_TIMEOUT_SECONDS)


def _payload(result: subprocess.CompletedProcess[str]) -> dict[str, object]:
    """The JSON object a ``git-ops`` run printed on its last standard-output line."""
    payload: dict[str, object] = json.loads(result.stdout.strip().splitlines()[-1])
    return payload


def _messages(unit_file: Path) -> list[str]:
    """The audit comments of a work-unit file with their ``[<time>] [<agent>]`` prefix removed, oldest first."""
    return [
        line.split("] ", 2)[2]
        for line in unit_file.read_text(encoding="utf-8").partition("## Comments")[2].splitlines()
        if line.startswith("[")
    ]


def _branch_tip_on_origin(ws: SeededWorkspace) -> str | None:
    return remote_refs(ws.bare).get(f"refs/heads/{ws.branch}")


def _throttle_directory(ws: SeededWorkspace) -> Path:
    return ws.root / ".devbench" / "notify-throttle"


def _add_second_unit(ws: SeededWorkspace) -> Path:
    """A second work unit of the same repository, whose Manifest names ``OTHER_FILE``; return its file."""
    text = ws.unit_file.read_text(encoding="utf-8").replace(UNIT_ID, SECOND_UNIT_ID).replace(APP_FILE, OTHER_FILE)
    unit_file = ws.unit_file.with_name(f"{SECOND_UNIT_ID}.md")
    unit_file.write_text(text, encoding="utf-8")
    index = ws.root / "BACKLOG.md"
    index.write_text(
        index.read_text(encoding="utf-8")
        + f"| {SECOND_UNIT_ID} | Sample Task | Task | in-progress | None | {REPO} | `backlog/{SECOND_UNIT_ID}.md` |\n",
        encoding="utf-8",
    )
    return unit_file


@pytest.mark.integration
@pytest.mark.usefixtures("pinned_scanner")
class TestPushAfterDeferredCommit:
    """The shared branch reaches ``origin`` after each deferred commit, unless the toggle is off."""

    def test_a_deferred_commit_is_pushed_and_the_json_line_says_ok(
        self, seed_workspace: Callable[..., SeededWorkspace]
    ) -> None:
        """AC-2: the key is absent, ``origin`` is a local bare repository, and the branch there equals ``HEAD``."""
        ws = seed_workspace(mode="single-branch")
        ws.stage(APP_FILE, "VALUE = 1\n")

        result = _git_ops(ws)

        assert result.returncode == 0, result.stdout + result.stderr
        assert _payload(result) == {"unit_id": UNIT_ID, "mode": "deferred", "branch": ws.branch, "push": "ok"}
        assert _branch_tip_on_origin(ws) == git(ws.clone, "rev-parse", "HEAD")
        assert f"{BRANCH_PUSHED_TAG} {UNIT_ID} {ws.branch} -> origin" in result.stderr
        assert _messages(ws.unit_file)[-1].startswith("[COMMIT_DEFERRED]")
        assert not _throttle_directory(ws).exists()

    def test_with_the_toggle_off_the_commit_stays_local_and_the_json_line_says_off(
        self, seed_workspace: Callable[..., SeededWorkspace]
    ) -> None:
        """AC-3: ``push_after_commit: false`` commits, pushes nothing and leaves the branch off ``origin``."""
        ws = seed_workspace(mode="single-branch", git_ops_extra="  push_after_commit: false\n")
        ws.stage(APP_FILE, "VALUE = 1\n")

        result = _git_ops(ws)

        assert result.returncode == 0, result.stdout + result.stderr
        assert _payload(result) == {"unit_id": UNIT_ID, "mode": "deferred", "branch": ws.branch, "push": "off"}
        assert _branch_tip_on_origin(ws) is None
        assert git(ws.clone, "log", "-1", "--format=%s") == UNIT_SUBJECT
        assert BRANCH_PUSHED_TAG not in result.stderr
        assert _messages(ws.unit_file)[-1].startswith("[COMMIT_DEFERRED]")

    def test_a_commit_whose_push_failed_is_carried_by_the_next_run(
        self, seed_workspace: Callable[..., SeededWorkspace], tmp_path: Path
    ) -> None:
        """AC-7: after a failed push, a re-run with nothing to commit pushes the earlier commit."""
        ws = seed_workspace(mode="single-branch")
        ws.stage(APP_FILE, "VALUE = 1\n")
        moved = tmp_path / "origin-moved-away.git"
        ws.bare.rename(moved)

        first = _git_ops(ws)

        assert first.returncode == 0, first.stdout + first.stderr
        assert _payload(first)["push"] == "failed"
        committed = git(ws.clone, "rev-parse", "HEAD")
        moved.rename(ws.bare)
        assert _branch_tip_on_origin(ws) is None

        second = _git_ops(ws)

        assert second.returncode == 0, second.stdout + second.stderr
        assert "Nothing to commit on branch" in second.stderr
        assert _payload(second)["push"] == "ok"
        assert git(ws.clone, "rev-parse", "HEAD") == committed
        assert _branch_tip_on_origin(ws) == committed

    def test_a_no_output_unit_still_pushes_the_cleanup_commit_made_in_the_same_run(
        self, seed_workspace: Callable[..., SeededWorkspace]
    ) -> None:
        """AC-8: the unit completes without a commit of its own, and the branch on ``origin`` equals ``HEAD``."""
        ws = seed_workspace(mode="single-branch", no_output=True)
        commit_file(ws.clone, "pkg/__pycache__/mod.pyc", "compiled\n", "track a compiled file")

        result = _git_ops(ws)

        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout == ""
        assert git(ws.clone, "log", "-1", "--format=%s") == DEVBENCH_INLINE_CLEANUP_COMMIT_MESSAGE
        assert _branch_tip_on_origin(ws) == git(ws.clone, "rev-parse", "HEAD")
        assert _messages(ws.unit_file)[0].startswith("[GIT_OPS_NO_OUTPUT]")

    def test_a_second_unit_pushes_only_its_own_commit(self, seed_workspace: Callable[..., SeededWorkspace]) -> None:
        """AC-2 for a second unit: the branch on ``origin`` moves from the first unit's commit to the second's."""
        ws = seed_workspace(mode="single-branch")
        _add_second_unit(ws)
        ws.stage(APP_FILE, "VALUE = 1\n")
        first = _git_ops(ws)
        assert first.returncode == 0, first.stdout + first.stderr
        first_tip = git(ws.clone, "rev-parse", "HEAD")
        assert _branch_tip_on_origin(ws) == first_tip
        ws.stage(OTHER_FILE, "VALUE = 2\n")

        second = _git_ops(ws, SECOND_UNIT_ID)

        assert second.returncode == 0, second.stdout + second.stderr
        assert _payload(second) == {"unit_id": SECOND_UNIT_ID, "mode": "deferred", "branch": ws.branch, "push": "ok"}
        second_tip = git(ws.clone, "rev-parse", "HEAD")
        assert second_tip != first_tip
        assert _branch_tip_on_origin(ws) == second_tip
        assert git(ws.bare, "rev-list", f"{first_tip}..refs/heads/{ws.branch}").splitlines() == [second_tip]


@pytest.mark.integration
@pytest.mark.usefixtures("pinned_scanner")
class TestPushFailureWarns:
    """A failed push is a warning: exit 0, the commit stays, and the audit trail says what to do."""

    @staticmethod
    def _assert_reported(ws: SeededWorkspace, result: subprocess.CompletedProcess[str]) -> str:
        """Check everything a failed push has in common and return the reason the warning gives."""
        assert result.returncode == 0, result.stdout + result.stderr
        assert _payload(result) == {"unit_id": UNIT_ID, "mode": "deferred", "branch": ws.branch, "push": "failed"}
        assert git(ws.clone, "log", "-1", "--format=%s") == UNIT_SUBJECT
        warning_prefix = f"{PUSH_AFTER_COMMIT_FAILED_TAG} {UNIT_ID} branch={ws.branch}: "
        logged = [line for line in result.stderr.splitlines() if f"{PUSH_AFTER_COMMIT_FAILED_TAG} {UNIT_ID} " in line]
        assert len(logged) == 1
        warning = logged[0][logged[0].index(PUSH_AFTER_COMMIT_FAILED_TAG) :]
        assert warning.startswith(warning_prefix)
        assert warning.endswith(f". {SAFE_LOCALLY_TAIL}")
        *_, failure_comment, deferred_comment = _messages(ws.unit_file)
        assert failure_comment == warning.replace(f" {UNIT_ID} ", " ", 1)
        assert deferred_comment.startswith("[COMMIT_DEFERRED]")
        assert not _throttle_directory(ws).exists()
        return warning.removeprefix(warning_prefix).removesuffix(f". {SAFE_LOCALLY_TAIL}")

    def test_a_branch_that_diverged_on_origin_is_rejected_and_never_forced(
        self, seed_workspace: Callable[..., SeededWorkspace], tmp_path: Path
    ) -> None:
        """AC-6, non-fast-forward: git's reason names the rejection and the other commit stays on ``origin``."""
        ws = seed_workspace(mode="single-branch")
        other = tmp_path / "other-clone"
        subprocess.run(["git", "clone", "-q", str(ws.bare), str(other)], check=True, capture_output=True)
        ensure_identity(other)
        git(other, "checkout", "-q", "-b", ws.branch)
        other_tip = commit_file(other, "other.txt", "someone else\n", "divergent work")
        git(other, "push", "-q", "origin", ws.branch)
        ws.stage(APP_FILE, "VALUE = 1\n")

        result = _git_ops(ws)

        assert "rejected" in self._assert_reported(ws, result)
        assert _branch_tip_on_origin(ws) == other_tip

    def test_an_origin_that_moved_away_is_a_reported_failure(
        self, seed_workspace: Callable[..., SeededWorkspace], tmp_path: Path
    ) -> None:
        """AC-6, unreachable origin: the commit is kept and the reason is git's own."""
        ws = seed_workspace(mode="single-branch")
        ws.stage(APP_FILE, "VALUE = 1\n")
        ws.bare.rename(tmp_path / "origin-moved-away.git")

        result = _git_ops(ws)

        reason = self._assert_reported(ws, result)
        assert reason
        assert "\n" not in reason

    def test_a_broker_nobody_listens_to_is_a_reported_failure_with_the_unavailable_tag(
        self, seed_workspace: Callable[..., SeededWorkspace], tmp_path: Path
    ) -> None:
        """AC-6, dead broker: the reason starts ``[BROKER_UNAVAILABLE]`` and does not name the socket."""
        ws = seed_workspace(mode="single-branch")
        ws.stage(APP_FILE, "VALUE = 1\n")
        nowhere = tmp_path / "nothing-listens-here.sock"

        result = _git_ops(ws, env={**ws.env, BROKER_SOCKET_ENV_VAR: str(nowhere)})

        reason = self._assert_reported(ws, result)
        assert reason.startswith("[BROKER_UNAVAILABLE]")
        assert str(nowhere) not in result.stderr
        assert str(nowhere) not in ws.comments
        assert _branch_tip_on_origin(ws) is None

    def test_a_token_in_the_failure_text_reaches_no_output_comment_or_directory(
        self,
        seed_workspace: Callable[..., SeededWorkspace],
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """AC-6 and the token rule: git echoes the path of ``origin``, the path holds the token, nothing shows it."""
        token = fake_token()
        ws = seed_workspace(
            mode="single-branch", token=token, remote_url=lambda _repo: str(tmp_path / f"missing-{token}.git")
        )
        ws.stage(APP_FILE, "VALUE = 1\n")

        result = _git_ops(ws)

        reason = self._assert_reported(ws, result)
        assert reason
        assert_secret_absent(token, caplog, ws.comments, result.stdout, result.stderr, ws.findings_dir)


@pytest.mark.integration
class TestTheRunHelperIsBounded:
    """``SeededWorkspace.run`` hands its timeout to the subprocess, so a hung command fails its test."""

    def test_the_timeout_reaches_the_subprocess_and_defaults_to_none(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        given: list[object] = []

        def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            given.append(kwargs["timeout"])
            return subprocess.CompletedProcess(command, 0, "", "")

        monkeypatch.setattr(subprocess, "run", fake_run)
        ws = SeededWorkspace(
            root=tmp_path,
            clone=tmp_path,
            bare=tmp_path,
            unit_file=tmp_path / "unit.md",
            env={},
            branch="main",
            findings_dir=tmp_path,
        )

        ws.run("version", timeout=7)
        ws.run("version")

        assert given == [7, None]

    def test_the_shared_bound_is_a_positive_number_of_whole_seconds(self) -> None:
        assert isinstance(SUBPROCESS_TIMEOUT_SECONDS, int)
        assert SUBPROCESS_TIMEOUT_SECONDS > 0
