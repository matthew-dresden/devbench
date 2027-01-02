"""Integration tests for the secret-scan push gate (spec 2 FR-8, FR-9; AC-33, AC-35, AC-37, AC-38, AC-41).

The real pinned gitleaks runs against a local bare repository acting as ``origin``. Tokens are built at
runtime from a seeded generator, and every test that triggers a finding proves through
``assert_secret_absent`` that the value reached no log, comment, stdout, stderr or findings file.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from test_integration.conftest import (
    FINDING_KEYS,
    FINDINGS_FILE_KEYS,
    REPO,
    UNIT_ID,
    BareOrigin,
    SeededWorkspace,
    assert_secret_absent,
    commit_file,
    fake_token,
    git,
    remote_refs,
    write_fake_scanner,
)

from devbench import log_setup, push_broker, secret_scan
from devbench.constants import GITLEAKS_VERSION
from devbench.github import git_ops
from devbench.github.git_ops import GitOpsService
from devbench.secret_scan import SecretFindings, SecretScanError

ALLOWED_REPO = "example-org/git-repo"


@dataclass
class RecordedCall:
    cmd: list[str]
    rc: int
    stderr: str


@pytest.fixture(autouse=True)
def _broker(bare_origin: BareOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> push_broker.Broker:
    """Run every remote operation in an in-process broker whose remote is the bare origin.

    A local-path remote ignores credentials and the broker holds a dummy: nothing may read a developer's real
    token (rule 1). The remote is substituted through the broker's own ``remote_url``, never through the checkout.
    """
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
def recorded(monkeypatch: pytest.MonkeyPatch) -> list[RecordedCall]:
    """Record every command ``git_ops`` and ``secret_scan`` run, with its exit code and standard error."""
    real = secret_scan.run_command
    calls: list[RecordedCall] = []

    def spy(cmd: list[str], *args: Any, **kwargs: Any) -> tuple[int, str, str]:
        rc, stdout, stderr = real(cmd, *args, **kwargs)
        calls.append(RecordedCall(list(cmd), rc, stderr))
        return rc, stdout, stderr

    monkeypatch.setattr(secret_scan, "run_command", spy)
    monkeypatch.setattr(git_ops, "run_command", spy)
    monkeypatch.setattr(push_broker, "run_command", spy)
    return calls


def _gitleaks_scans(calls: list[RecordedCall]) -> list[RecordedCall]:
    """The recorded gitleaks ``git`` range scans (not ``version``, not ``stdin``)."""
    return [call for call in calls if Path(call.cmd[0]).name == "gitleaks" and call.cmd[1] == "git"]


def _branch(origin: BareOrigin, name: str = "feature/x") -> str:
    git(origin.clone, "checkout", "-q", "-b", name)
    return name


@pytest.mark.integration
class TestRangeScanAgainstABareOrigin:
    """AC-33: the scanned range comes from the server's live advertisement."""

    def test_two_unpushed_commits_above_a_pushed_base_are_scanned_as_two_commits(
        self, bare_origin: BareOrigin, pinned_scanner: Path, recorded: list[RecordedCall]
    ) -> None:
        _branch(bare_origin)
        commit_file(bare_origin.clone, "one.txt", "one\n", "first")
        tip = commit_file(bare_origin.clone, "two.txt", "two\n", "second")

        receipt = GitOpsService().scan_before_push(ALLOWED_REPO, bare_origin.clone, "feature/x")

        assert receipt.commits == 2
        assert receipt.src_sha == tip
        (scan,) = _gitleaks_scans(recorded)
        assert f"--log-opts={tip} --not {bare_origin.base}" in scan.cmd
        assert "2 commits scanned" in scan.stderr
        assert any("ls-remote" in call.cmd for call in recorded), "the server's advertisement is read, by the broker"

    def test_a_stale_remote_tracking_ref_does_not_hide_a_secret(
        self, bare_origin: BareOrigin, pinned_scanner: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        token = fake_token()
        _branch(bare_origin)
        leak = commit_file(bare_origin.clone, "src/leak.py", f'TOKEN = "{token}"\n', "add a credential")
        git(bare_origin.clone, "push", "-q", "origin", "feature/x")
        assert GitOpsService().scan_before_push(ALLOWED_REPO, bare_origin.clone, "feature/x").commits == 0
        subprocess.run(["git", "-C", str(bare_origin.bare), "update-ref", "-d", "refs/heads/feature/x"], check=True)
        assert git(bare_origin.clone, "rev-parse", "refs/remotes/origin/feature/x") == leak

        with pytest.raises(SecretFindings) as raised:
            GitOpsService().scan_before_push(ALLOWED_REPO, bare_origin.clone, "feature/x")

        assert [(f.rule_id, f.file, f.line, f.commit, f.source) for f in raised.value.findings] == [
            ("github-pat", "src/leak.py", 1, leak, "push-range")
        ]
        assert raised.value.source == "push-range"
        assert_secret_absent(token, caplog, "", str(raised.value), repr(raised.value.findings), None)

    def test_an_up_to_date_branch_returns_a_zero_commit_receipt_without_a_range_scan(
        self, bare_origin: BareOrigin, pinned_scanner: Path, recorded: list[RecordedCall]
    ) -> None:
        receipt = GitOpsService().scan_before_push(ALLOWED_REPO, bare_origin.clone, "main")

        assert receipt.commits == 0
        assert receipt.src_sha == bare_origin.base
        assert _gitleaks_scans(recorded) == []

    def test_a_scanner_that_fails_open_with_zero_commits_scanned_pushes_nothing(
        self, bare_origin: BareOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_bin = tmp_path / "fake-bin"
        fake_bin.mkdir()
        write_fake_scanner(fake_bin, version=GITLEAKS_VERSION, scan_stderr="INF 0 commits scanned.")
        monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
        _branch(bare_origin)
        commit_file(bare_origin.clone, "one.txt", "one\n", "first")
        refs_before = remote_refs(bare_origin.bare)

        with pytest.raises(SecretScanError, match=r"scanned 0 commit\(s\) but 1 were expected"):
            GitOpsService().push_branch(ALLOWED_REPO, bare_origin.clone, "feature/x")

        assert remote_refs(bare_origin.bare) == refs_before


@pytest.mark.integration
class TestARepositoryCannotSuppressTheScan:
    """AC-37: the target repo's own gitleaks files and comments have no effect on devbench's scan."""

    @staticmethod
    def _plant_suppression(origin: BareOrigin, method: str, token: str) -> str:
        """Commit a credential and a way to suppress it; return the commit holding the credential."""
        clone = origin.clone
        if method == "inline-allow-comment":
            return commit_file(clone, "src/leak.py", f'TOKEN = "{token}"  # gitleaks:allow\n', "add a credential")
        leak = commit_file(clone, "src/leak.py", f'TOKEN = "{token}"\n', "add a credential")
        if method == "gitleaks-toml-allowlist":
            rules = "[extend]\nuseDefault = true\n\n[allowlist]\npaths = ['''src/leak\\.py''']\n"
            commit_file(clone, ".gitleaks.toml", rules, "allowlist the file")
        else:
            commit_file(clone, ".gitleaksignore", f"{leak}:src/leak.py:github-pat:1\n", "ignore the finding")
        return leak

    @pytest.mark.parametrize("method", ["gitleaks-toml-allowlist", "gitleaksignore", "inline-allow-comment"])
    def test_each_suppression_still_produces_the_finding(
        self, bare_origin: BareOrigin, pinned_scanner: Path, caplog: pytest.LogCaptureFixture, method: str
    ) -> None:
        token = fake_token()
        _branch(bare_origin)
        leak = self._plant_suppression(bare_origin, method, token)

        # Control: scanned the ordinary way, the repository's own configuration suppresses the finding,
        # so the assertion below fails for a scan that honours it.
        control = subprocess.run(
            [str(pinned_scanner), "git", "--no-banner", "--redact", "--exit-code", "3", str(bare_origin.clone)],
            cwd=bare_origin.clone,
            capture_output=True,
            text=True,
            check=False,
        )
        assert control.returncode == 0, "the suppression did not work for an ordinary scan, so this test proves nothing"

        with pytest.raises(SecretFindings) as raised:
            GitOpsService().scan_before_push(ALLOWED_REPO, bare_origin.clone, "feature/x")

        commits = {finding.commit for finding in raised.value.findings}
        assert leak in commits
        assert {finding.rule_id for finding in raised.value.findings} == {"github-pat"}
        assert_secret_absent(token, caplog, "", str(raised.value), repr(raised.value.findings), None)


@pytest.mark.integration
class TestMessagesAreScanned:
    """AC-38: a token in a commit message or an annotated tag message is refused."""

    def test_a_token_in_a_commit_message_with_clean_content_is_refused(
        self, bare_origin: BareOrigin, pinned_scanner: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        token = fake_token()
        _branch(bare_origin)
        leak = commit_file(bare_origin.clone, "ok.txt", "clean content\n", f"use the credential {token}")

        with pytest.raises(SecretFindings) as raised:
            GitOpsService().scan_before_push(ALLOWED_REPO, bare_origin.clone, "feature/x")

        (finding,) = raised.value.findings
        assert finding.source == "commit-message"
        assert finding.commit == leak
        assert finding.file is None
        assert finding.rule_id == "github-pat"
        assert raised.value.source == "commit-message"
        assert_secret_absent(token, caplog, "", str(raised.value), repr(raised.value.findings), None)

    def test_an_annotated_tag_message_holding_a_token_is_refused_and_no_tag_is_made(
        self, bare_origin: BareOrigin, pinned_scanner: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        token = fake_token()
        refs_before = remote_refs(bare_origin.bare)

        with pytest.raises(SecretFindings) as raised:
            GitOpsService().create_tag(ALLOWED_REPO, bare_origin.clone, "v1.0.0", f"Release with {token}")

        assert raised.value.source == "commit-message"
        assert git(bare_origin.clone, "tag", "-l") == ""
        assert remote_refs(bare_origin.bare) == refs_before
        assert_secret_absent(token, caplog, "", str(raised.value), repr(raised.value.findings), None)


@pytest.mark.integration
class TestNoSecretReachesARecordAtDebug:
    """A secret in a commit message, or on a removed line of a staged fix, reaches no record at an explicit DEBUG."""

    def test_a_token_in_a_commit_message_reaches_no_record_at_debug(
        self,
        bare_origin: BareOrigin,
        pinned_scanner: Path,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        # setup_logging replaces the handlers of the root logger, caplog's among them, so the capture handler is put
        # back after it: one scan is read through the log records, the log file and standard error.
        log_file = tmp_path / "orchestrator.log"
        monkeypatch.setenv("DEVBENCH_LOG_FILE", str(log_file))
        monkeypatch.setenv("DEVBENCH_LOG_LEVEL", "DEBUG")
        assert log_setup.setup_logging() == log_file
        logging.getLogger().addHandler(caplog.handler)
        caplog.set_level(logging.DEBUG)
        token = fake_token()
        _branch(bare_origin)
        leak = commit_file(bare_origin.clone, "ok.txt", "clean content\n", f"use the credential {token}")

        with pytest.raises(SecretFindings) as raised:
            GitOpsService().scan_before_push(ALLOWED_REPO, bare_origin.clone, "feature/x")

        (finding,) = raised.value.findings
        assert finding.commit == leak
        for handler in logging.getLogger().handlers:
            handler.flush()
        standard_error = capsys.readouterr().err
        for channel in (caplog.text, log_file.read_text(encoding="utf-8"), standard_error):
            assert "git cmd=" in channel
            assert "git exit=" in channel
        assert_secret_absent(
            token,
            caplog,
            "",
            str(raised.value),
            standard_error + repr(raised.value.findings),
            None,
            log_files=[log_file],
        )

    def test_a_token_on_a_removed_line_of_a_staged_fix_reaches_no_record_at_debug(
        self, bare_origin: BareOrigin, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        token = fake_token()
        _branch(bare_origin)
        clone = bare_origin.clone
        commit_file(clone, "leak.txt", f"key = {token}\n", "add a credential")
        (clone / "leak.txt").write_text("key = removed\n", encoding="utf-8")
        git(clone, "add", "leak.txt")

        assert GitOpsService().staged_secret_suppressions(clone) == []

        assert any("-U0" in message for message in caplog.messages if message.startswith("git cmd="))
        assert_secret_absent(token, caplog, "", "", "", None)


@pytest.mark.integration
class TestCleanContentIsPushed:
    """Positive controls: the gate lets clean content through and the push really lands."""

    def test_push_branch_uploads_a_clean_branch(self, bare_origin: BareOrigin, pinned_scanner: Path) -> None:
        _branch(bare_origin)
        commit_file(bare_origin.clone, "one.txt", "one\n", "first")
        tip = commit_file(bare_origin.clone, "two.txt", "two\n", "second")

        GitOpsService().push_branch(ALLOWED_REPO, bare_origin.clone, "feature/x")

        assert remote_refs(bare_origin.bare)["refs/heads/feature/x"] == tip

    def test_commit_and_push_commits_and_uploads_staged_clean_work(
        self, bare_origin: BareOrigin, pinned_scanner: Path
    ) -> None:
        _branch(bare_origin)
        (bare_origin.clone / "work.py").write_text("print('clean')\n", encoding="utf-8")

        GitOpsService().commit_and_push(
            ALLOWED_REPO, bare_origin.clone, "feature/x", "add work", manifest_files=["work.py"]
        )

        assert remote_refs(bare_origin.bare)["refs/heads/feature/x"] == git(bare_origin.clone, "rev-parse", "HEAD")
        assert git(bare_origin.clone, "log", "-1", "--format=%s") == "add work"

    def test_create_tag_uploads_a_tag_with_a_clean_message(self, bare_origin: BareOrigin, pinned_scanner: Path) -> None:
        GitOpsService().create_tag(ALLOWED_REPO, bare_origin.clone, "v1.0.0", "Release 1.0.0")

        assert "refs/tags/v1.0.0" in remote_refs(bare_origin.bare)

    def test_a_staged_secret_is_refused_before_it_becomes_a_commit(
        self, bare_origin: BareOrigin, pinned_scanner: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        token = fake_token()
        _branch(bare_origin)
        head = git(bare_origin.clone, "rev-parse", "HEAD")
        (bare_origin.clone / "leak.py").write_text(f'TOKEN = "{token}"\n', encoding="utf-8")

        with pytest.raises(SecretFindings) as raised:
            GitOpsService().commit_local(
                ALLOWED_REPO, bare_origin.clone, "feature/x", "add leak", manifest_files=["leak.py"]
            )

        assert [(f.rule_id, f.file, f.line, f.commit, f.source) for f in raised.value.findings] == [
            ("github-pat", "leak.py", 1, None, "staged")
        ]
        assert git(bare_origin.clone, "rev-parse", "HEAD") == head
        assert_secret_absent(token, caplog, "", str(raised.value), repr(raised.value.findings), None)


@pytest.mark.integration
class TestGitOpsCommandsRefuseSecrets:
    """AC-35 and AC-36 through the real commands, run as subprocesses against a seeded workspace.

    ``git-ops`` sends a staged or range finding to the executor fix loop (exit 4, ``[SECRET_SCAN_FAIL]``;
    ``tests/test_integration/test_secret_fix_loop.py`` covers the loop). ``git-ops-finalize`` has no unit to send
    a finding back to, so it keeps exit 1 and ``[SECRET_SCAN_BLOCKED]``.
    """

    def test_git_ops_refuses_a_staged_secret_and_leaves_no_commit_or_ref(
        self,
        seed_workspace: Callable[..., SeededWorkspace],
        pinned_scanner: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        token = fake_token()
        ws = seed_workspace()
        head = git(ws.clone, "rev-parse", "HEAD")
        refs = remote_refs(ws.bare)
        ws.stage("src/app.py", f'TOKEN = "{token}"\n')

        result = ws.run("git-ops", UNIT_ID)

        assert result.returncode == 4, result.stdout + result.stderr
        flagged = (
            f"[SECRET_SCAN_FAIL] attempt=1/3 source=staged findings=.devbench/secret-findings/{UNIT_ID}-1.json: "
            "github-pat src/app.py:1"
        )
        assert flagged in ws.comments
        assert git(ws.clone, "rev-parse", "HEAD") == head
        assert remote_refs(ws.bare) == refs
        assert_secret_absent(token, caplog, ws.comments, result.stdout, result.stderr, ws.findings_dir)

    def test_git_ops_finalize_refuses_a_staged_secret_with_exit_1(
        self,
        seed_workspace: Callable[..., SeededWorkspace],
        pinned_scanner: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        token = fake_token()
        ws = seed_workspace(mode="single-branch", status="done")
        head = git(ws.clone, "rev-parse", "HEAD")
        refs = remote_refs(ws.bare)
        ws.stage("src/app.py", f'TOKEN = "{token}"\n')

        result = ws.run("git-ops-finalize", REPO)

        assert result.returncode == 1, result.stdout + result.stderr
        blocked = "[SECRET_SCAN_BLOCKED] source=staged: github-pat src/app.py:1"
        assert blocked in result.stderr
        assert blocked in ws.comments
        assert git(ws.clone, "rev-parse", "HEAD") == head
        assert remote_refs(ws.bare) == refs
        assert_secret_absent(token, caplog, ws.comments, result.stdout, result.stderr, ws.findings_dir)

    def test_a_secret_committed_outside_devbench_refuses_the_next_push(
        self,
        seed_workspace: Callable[..., SeededWorkspace],
        pinned_scanner: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        token = fake_token()
        ws = seed_workspace()
        leak = commit_file(ws.clone, "src/leak.py", f'TOKEN = "{token}"\n', "made outside devbench")
        refs = remote_refs(ws.bare)
        ws.stage("src/app.py", "print('clean')\n")

        result = ws.run("git-ops", UNIT_ID)

        assert result.returncode == 4, result.stdout + result.stderr
        flagged = (
            f"[SECRET_SCAN_FAIL] attempt=1/3 source=push-range findings=.devbench/secret-findings/{UNIT_ID}-1.json: "
            f"github-pat src/leak.py:1 @{leak[:7]}"
        )
        assert flagged in ws.comments
        assert remote_refs(ws.bare) == refs
        assert_secret_absent(token, caplog, ws.comments, result.stdout, result.stderr, ws.findings_dir)

    def test_a_missing_scanner_exits_1_with_an_error_tag_and_pushes_nothing(
        self, seed_workspace: Callable[..., SeededWorkspace], tmp_path: Path
    ) -> None:
        ws = seed_workspace()
        git_only = tmp_path / "git-only-bin"
        git_only.mkdir()
        real_git = shutil.which("git")
        assert real_git is not None
        wrapper = git_only / "git"
        wrapper.write_text(f'#!/bin/sh\nexec "{real_git}" "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
        head = git(ws.clone, "rev-parse", "HEAD")
        refs = remote_refs(ws.bare)
        ws.stage("src/app.py", "print('clean')\n")

        result = ws.run("git-ops", UNIT_ID, env={**ws.env, "PATH": str(git_only)})

        assert result.returncode == 1, result.stdout + result.stderr
        assert f"[SECRET_SCAN_ERROR] secret scanner: gitleaks {GITLEAKS_VERSION} is required" in result.stderr
        assert "[SECRET_SCAN_ERROR]" in ws.comments
        assert git(ws.clone, "rev-parse", "HEAD") == head
        assert remote_refs(ws.bare) == refs


@pytest.mark.unit
class TestRedactionHelper:
    """AC-41: the shared helper fails for a secret in any channel and for a findings file outside Section 5.7."""

    TOKEN = fake_token(3)
    LEAKY = f"oops {TOKEN}"

    def _call(
        self,
        caplog: pytest.LogCaptureFixture,
        *,
        comments: str | list[str] = "[SECRET_SCAN_BLOCKED] source=staged: github-pat a.py:1",
        stdout: str = "",
        stderr: str = "",
        findings_dir: Path | None = None,
    ) -> None:
        assert_secret_absent(self.TOKEN, caplog, comments, stdout, stderr, findings_dir)

    def test_passes_when_the_secret_is_in_no_channel(self, caplog: pytest.LogCaptureFixture) -> None:
        self._call(caplog)

    @pytest.mark.parametrize(
        ("channel", "kwargs"),
        [
            pytest.param("an audit comment", {"comments": LEAKY}, id="comment"),
            pytest.param("an audit comment", {"comments": ["clean", LEAKY]}, id="comment-list"),
            pytest.param("stdout", {"stdout": LEAKY}, id="stdout"),
            pytest.param("stderr", {"stderr": LEAKY}, id="stderr"),
        ],
    )
    def test_fails_when_the_secret_is_in_a_text_channel(
        self, caplog: pytest.LogCaptureFixture, channel: str, kwargs: dict[str, Any]
    ) -> None:
        with pytest.raises(AssertionError, match=f"the secret value reached {channel}"):
            self._call(caplog, **kwargs)

    def test_fails_when_the_secret_is_in_a_log_record(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.INFO):
            logging.getLogger("redaction-helper-test").info("found %s", self.TOKEN)

        with pytest.raises(AssertionError, match="a log record"):
            self._call(caplog)

    def test_fails_when_the_secret_is_in_a_log_file(self, caplog: pytest.LogCaptureFixture, tmp_path: Path) -> None:
        log_file = tmp_path / "run.log"
        log_file.write_text(f"git exit=0 stdout={self.LEAKY!r}\n", encoding="utf-8")

        with pytest.raises(AssertionError, match="the secret value reached a log file"):
            assert_secret_absent(self.TOKEN, caplog, "", "", "", None, log_files=[log_file])

    def test_passes_when_a_log_file_is_clean(self, caplog: pytest.LogCaptureFixture, tmp_path: Path) -> None:
        log_file = tmp_path / "run.log"
        log_file.write_text("git exit=0 stdout=<13 chars> stderr=<0 chars>\n", encoding="utf-8")

        assert_secret_absent(self.TOKEN, caplog, "", "", "", None, log_files=[log_file])

    def test_a_log_file_that_does_not_exist_is_an_error(self, caplog: pytest.LogCaptureFixture, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            assert_secret_absent(self.TOKEN, caplog, "", "", "", None, log_files=[tmp_path / "absent.log"])

    def test_fails_when_the_secret_is_in_a_findings_file(
        self, caplog: pytest.LogCaptureFixture, tmp_path: Path
    ) -> None:
        (tmp_path / "u-1.json").write_text(f'{{"findings": [], "note": "{self.TOKEN}"}}', encoding="utf-8")

        with pytest.raises(AssertionError, match=r"findings file u-1\.json"):
            self._call(caplog, findings_dir=tmp_path)

    def test_fails_when_a_findings_file_holds_a_key_outside_the_shape(
        self, caplog: pytest.LogCaptureFixture, tmp_path: Path
    ) -> None:
        (tmp_path / "u-1.json").write_text('{"unit_id": "u", "message": "a commit message"}', encoding="utf-8")

        with pytest.raises(AssertionError, match=r"outside the Section 5\.7 shape"):
            self._call(caplog, findings_dir=tmp_path)

    def test_fails_when_a_finding_holds_a_key_outside_the_shape(
        self, caplog: pytest.LogCaptureFixture, tmp_path: Path
    ) -> None:
        (tmp_path / "u-1.json").write_text(
            '{"unit_id": "u", "findings": [{"rule_id": "r", "file": null, "line": 1, "commit": null, "author": "a"}]}',
            encoding="utf-8",
        )

        with pytest.raises(AssertionError, match=r"finding keys outside the Section 5\.7 shape"):
            self._call(caplog, findings_dir=tmp_path)

    def test_accepts_a_findings_file_in_the_section_5_7_shape(
        self, caplog: pytest.LogCaptureFixture, tmp_path: Path
    ) -> None:
        document = (
            '{"unit_id": "E1", "attempt": 1, "max_attempts": 3, "source": "push-range", '
            '"history_rewrite_required": true, "findings": [{"rule_id": "github-pat", "file": "a.py", '
            '"line": 12, "commit": "9ab03d17"}]}'
        )
        (tmp_path / "E1-1.json").write_text(document, encoding="utf-8")

        self._call(caplog, findings_dir=tmp_path)

    def test_a_missing_findings_directory_is_fine(self, caplog: pytest.LogCaptureFixture, tmp_path: Path) -> None:
        self._call(caplog, findings_dir=tmp_path / "does-not-exist")

    def test_the_allowed_keys_are_the_spec_shape(self) -> None:
        assert {
            "unit_id",
            "attempt",
            "max_attempts",
            "source",
            "history_rewrite_required",
            "findings",
        } == FINDINGS_FILE_KEYS
        assert {"rule_id", "file", "line", "commit"} == FINDING_KEYS


@pytest.mark.unit
class TestPinnedScannerFixture:
    """Rule 9: a missing or different scanner fails the integration tests; it never skips them."""

    def test_fails_when_gitleaks_is_not_on_path(
        self, request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PATH", str(tmp_path))

        with pytest.raises(pytest.fail.Exception, match="make install-gitleaks"):
            request.getfixturevalue("pinned_scanner")

    def test_fails_when_gitleaks_is_another_version(
        self, request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_fake_scanner(tmp_path, version="0.0.1", scan_stderr="")
        monkeypatch.setenv("PATH", str(tmp_path))

        with pytest.raises(pytest.fail.Exception, match=r"found '0\.0\.1'"):
            request.getfixturevalue("pinned_scanner")

    def test_returns_the_binary_when_the_pin_is_installed(
        self, request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_fake_scanner(tmp_path, version=f"v{GITLEAKS_VERSION}", scan_stderr="")
        monkeypatch.setenv("PATH", str(tmp_path))

        assert request.getfixturevalue("pinned_scanner") == tmp_path / "gitleaks"
