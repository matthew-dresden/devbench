"""The check that git operations run before a commit: the tree to be committed needs a passing full-tier record.

``TestRequireVerifiedTree`` drives the check on real git repositories with the real service and the commands
``true``, ``false`` and a script that counts its runs; ``ensure_record`` is replaced only for the two outcomes that a
run cannot produce. ``TestWiring`` shows where ``GitOpsService`` calls it, and ``TestCommandMapping`` how the two
commands turn a refusal into exit code 1.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import signal
import threading
import typing
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest import mock
from unittest.mock import MagicMock

import pytest
from test_integration.conftest import git
from test_verification import surfaces
from test_verification.conftest import (
    OFF_CONFIGURATIONS,
    WAIT_LOOPS,
    CommitCheck,
    bounded,
    count_to,
    executions,
    sh,
    snapshot,
    stage,
    unmerge_a_path,
)

from devbench import cli, constants
from devbench.backlog.work_unit import WorkUnit, WorkUnitStatus, WorkUnitType
from devbench.verification.commit_check import VerificationRefusal
from devbench.verification.service import VerificationOutcome, keyed_state
from devbench.verification.state import CodeStateError

# One made-up key of 12 characters with 4 distinct ones: a value with more variety reads to the secret scanner as a key.
MADE_UP_KEY = "012301230123"
REFUSED_TEXT = f"FORGED [VERIFICATION_REFUSED] key={MADE_UP_KEY} result=pass"
LONG_ENOUGH_TO_BE_CUT = constants.VERIFICATION_DRIFT_PATHS_MAX + 5
EXPECTED_PHRASES = {
    "request": "verification could not be set up for this repository",
    "state": "the code state could not be computed",
    "record": "a record of this code state could not be read",
    "unstaged": "the staged tree is not the tree that was verified: these paths differ",
    "moved": "the code state changed while the record was being made",
    "failed": "the full tier failed for this tree",
    "aborted": "the run of the full tier for this tree was aborted",
    "running": "another run of the full tier for this tree had not finished when the wait ended",
}


def refuse(*args: object, **kwargs: object) -> None:
    raise AssertionError("a command was started")


def refusal_of(check: CommitCheck) -> VerificationRefusal:
    with pytest.raises(VerificationRefusal) as raised:
        check.call()
    return raised.value


def key_of(check: CommitCheck) -> str:
    """The full key of the state of the repository, for a request of the check."""
    return keyed_state(check.request()).key.digest


def forge_record_text(check: CommitCheck) -> None:
    """Put a made-up text in every free string field of the only record of the check."""
    (key_directory,) = check.key_directories()
    path = key_directory / "0001.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document.update(unit_id=REFUSED_TEXT, devbench_version=REFUSED_TEXT, commands=[REFUSED_TEXT])
    path.unlink()
    path.write_text(json.dumps(document), encoding="utf-8")


@pytest.fixture
def untouched_signals() -> Iterator[None]:
    """Fail when a test leaves a different handler for SIGINT or SIGTERM than it found."""
    before = {sent: signal.getsignal(sent) for sent in (signal.SIGINT, signal.SIGTERM)}
    yield
    assert {sent: signal.getsignal(sent) for sent in before} == before


class TestRequireVerifiedTree:
    @pytest.mark.parametrize("configured", OFF_CONFIGURATIONS)
    def test_a_repository_with_verification_off_returns_before_any_git_command(
        self, make_check: Callable[..., CommitCheck], tmp_path: Path, configured: str, untouched_signals: None
    ) -> None:
        check = make_check(commands=("false",), **OFF_CONFIGURATIONS[configured])
        before = snapshot(tmp_path)

        with (
            mock.patch("subprocess.Popen", refuse),
            mock.patch("devbench.verification.state.run_command", refuse),
            mock.patch("devbench.verification.service.run_commands", refuse),
            mock.patch("devbench.verification.commit_check.raise_on_termination", refuse),
        ):
            check.call()

        assert snapshot(tmp_path) == before
        assert not (check.workspace / ".devbench").exists()

    def test_a_decisive_pass_for_the_tree_lets_the_commit_through_with_zero_commands(
        self, make_check: Callable[..., CommitCheck], tmp_path: Path
    ) -> None:
        counter = tmp_path / "counter"
        check = make_check(commands=(count_to(counter),))
        check.record_as_another_consumer()

        with mock.patch("devbench.verification.service.run_commands", refuse):
            check.call()

        assert executions(counter) == 1
        assert check.results() == ["pass"]

    def test_a_decisive_fail_refuses_without_a_run(
        self, make_check: Callable[..., CommitCheck], tmp_path: Path
    ) -> None:
        counter = tmp_path / "counter"
        check = make_check(commands=(sh(f"echo run >> {counter}; exit 1"),))
        check.record_as_another_consumer()
        key = key_of(check)

        with mock.patch("devbench.verification.service.run_commands", refuse):
            refusal = refusal_of(check)

        assert executions(counter) == 1
        assert (refusal.reason, refusal.key, refusal.result, refusal.abort_reason) == (
            "failed",
            key[: constants.VERIFICATION_KEY_DISPLAY_LENGTH],
            "fail",
            None,
        )
        assert refusal.log == f".devbench/verification-records/{key}/0001.log"
        assert (check.workspace / refusal.log).is_file()
        assert check.results() == ["fail"]

    def test_with_no_record_the_tier_runs_once_and_a_pass_decides(
        self, make_check: Callable[..., CommitCheck], tmp_path: Path, untouched_signals: None
    ) -> None:
        counter = tmp_path / "counter"
        check = make_check(commands=(count_to(counter),))

        check.call()
        check.call()

        assert executions(counter) == 1
        assert check.results() == ["pass"]

    def test_with_no_record_and_a_failing_tier_the_check_refuses(
        self, make_check: Callable[..., CommitCheck], tmp_path: Path
    ) -> None:
        counter = tmp_path / "counter"
        check = make_check(commands=(sh(f"echo run >> {counter}; exit 1"),))

        first = refusal_of(check)
        second = refusal_of(check)

        assert (first.reason, first.result) == ("failed", "fail")
        assert (second.reason, second.key) == ("failed", first.key)
        assert executions(counter) == 1
        assert check.results() == ["fail"]

    @pytest.mark.parametrize(
        ("command", "timeout", "abort_reason"),
        [("sleep 30", 1, "timeout"), (sh("echo made > made-by-the-run.txt"), 30, "state_changed")],
        ids=["timeout", "state-changed"],
    )
    def test_an_aborted_record_refuses_naming_its_reason(
        self, make_check: Callable[..., CommitCheck], command: str, timeout: int, abort_reason: str
    ) -> None:
        check = make_check(commands=(command,), timeout=timeout)

        refusal = refusal_of(check)

        assert (refusal.reason, refusal.result, refusal.abort_reason) == ("aborted", "aborted", abort_reason)
        assert refusal.log is not None
        assert (check.workspace / refusal.log).is_file()
        assert check.results() == ["aborted"]

    def test_an_outcome_without_a_record_refuses_as_still_running(self, make_check: Callable[..., CommitCheck]) -> None:
        check = make_check()

        def gave_up_waiting(request: Any, store: Any) -> VerificationOutcome:
            return VerificationOutcome(keyed_state(request).key.digest, None, cached=False, waited_seconds=0.0)

        with mock.patch("devbench.verification.commit_check.ensure_record", gave_up_waiting):
            refusal = refusal_of(check)

        assert (refusal.reason, refusal.result, refusal.log) == ("running", None, None)
        assert refusal.key == key_of(check)[: constants.VERIFICATION_KEY_DISPLAY_LENGTH]

    def test_a_moved_key_refuses(self, make_check: Callable[..., CommitCheck]) -> None:
        check = make_check()
        stored = check.record_as_another_consumer()

        def another_state(request: Any, store: Any) -> VerificationOutcome:
            return VerificationOutcome("0" * 64, stored, cached=True, waited_seconds=0.0)

        with mock.patch("devbench.verification.commit_check.ensure_record", another_state):
            refusal = refusal_of(check)

        assert refusal.reason == "moved"
        assert refusal.key == key_of(check)[: constants.VERIFICATION_KEY_DISPLAY_LENGTH]

    @pytest.mark.parametrize("kind", ["edit", "untracked", "deletion"])
    def test_unstaged_edits_and_unignored_untracked_files_refuse_naming_the_paths_and_run_nothing(
        self, make_check: Callable[..., CommitCheck], tmp_path: Path, kind: str
    ) -> None:
        counter = tmp_path / "counter"
        check = make_check(commands=(count_to(counter),))
        if kind == "edit":
            (check.repo / "README.md").write_text("changed\n", encoding="utf-8")
        elif kind == "untracked":
            (check.repo / "new.txt").write_text("new\n", encoding="utf-8")
        else:
            (check.repo / "README.md").unlink()

        refusal = refusal_of(check)

        assert refusal.reason == "unstaged"
        assert refusal.paths == (("new.txt",) if kind == "untracked" else ("README.md",))
        assert refusal.key == key_of(check)[: constants.VERIFICATION_KEY_DISPLAY_LENGTH]
        assert executions(counter) == 0
        assert check.key_directories() == []

    def test_no_more_than_the_first_twenty_differing_paths_are_named(
        self, make_check: Callable[..., CommitCheck]
    ) -> None:
        check = make_check()
        for number in range(LONG_ENOUGH_TO_BE_CUT):
            (check.repo / f"untracked-{number:02d}.txt").write_text("x\n", encoding="utf-8")

        refusal = refusal_of(check)

        assert len(refusal.paths) == constants.VERIFICATION_DRIFT_PATHS_MAX
        assert refusal.paths == tuple(sorted(refusal.paths))

    def test_an_ignored_file_changes_nothing(self, make_check: Callable[..., CommitCheck], tmp_path: Path) -> None:
        counter = tmp_path / "counter"
        check = make_check(commands=(count_to(counter),))
        stage(check.repo, ".gitignore", "ignored-*.txt\n")
        (check.repo / "ignored-one.txt").write_text("one\n", encoding="utf-8")
        check.call()

        (check.repo / "ignored-two.txt").write_text("two\n", encoding="utf-8")
        check.call()

        assert executions(counter) == 1
        assert len(check.key_directories()) == 1

    @pytest.mark.parametrize("toplevel", ["workspace-root", "declared-exclude"])
    def test_excluded_paths_never_make_the_trees_differ(
        self, make_check: Callable[..., CommitCheck], tmp_path: Path, toplevel: str
    ) -> None:
        counter = tmp_path / "counter"
        check = make_check(commands=(count_to(counter),), exclude=("generated/**",))
        if toplevel == "workspace-root":
            check = CommitCheck(check.repo, check.repo, check.config)
            for relpath in ("BACKLOG.md", "backlog/E1-F1-S1-T1.md", "hook-logs.jsonl", "orchestrator.log"):
                (check.repo / relpath).parent.mkdir(parents=True, exist_ok=True)
                (check.repo / relpath).write_text("devbench writes this\n", encoding="utf-8")
        else:
            (check.repo / "generated").mkdir()
            (check.repo / "generated" / "out.txt").write_text("generated\n", encoding="utf-8")

        check.call()

        assert executions(counter) == 1
        assert check.results() == ["pass"]

    def test_a_staged_edit_of_an_excluded_tracked_path_moves_the_key_and_the_tier_runs_once_more(
        self, make_check: Callable[..., CommitCheck], tmp_path: Path
    ) -> None:
        counter = tmp_path / "counter"
        check = make_check(commands=(count_to(counter),), exclude=("docs/**",))
        stage(check.repo, "docs/notes.md", "first\n")
        check.call()

        (check.repo / "docs" / "notes.md").write_text("edited, not staged\n", encoding="utf-8")
        check.call()
        assert executions(counter) == 1

        stage(check.repo, "docs/notes.md", "edited and staged\n")
        check.call()
        assert executions(counter) == 2

    def test_a_changed_command_list_or_key_file_invalidates_the_record(
        self, make_check: Callable[..., CommitCheck], tmp_path: Path
    ) -> None:
        counter = tmp_path / "counter"
        check = make_check(commands=(count_to(counter),), key_files=("pins.txt",))
        stage(check.repo, "pins.txt", "one\n")
        check.call()
        assert executions(counter) == 1

        stage(check.repo, "pins.txt", "two\n")
        check.call()
        assert executions(counter) == 2

        longer = check.settings(commands=(count_to(counter), "true"), key_files=("pins.txt",))
        longer.call()
        assert executions(counter) == 3
        assert len(longer.key_directories()) == 3

    @pytest.mark.parametrize("artifact", ["unignored", "ignored"])
    def test_an_artifact_that_a_run_writes_is_the_drift_of_that_run(
        self, make_check: Callable[..., CommitCheck], artifact: str
    ) -> None:
        check = make_check(commands=(sh("echo made > artifact.txt"),))
        if artifact == "ignored":
            stage(check.repo, ".gitignore", "artifact.txt\n")
            check.call()
            assert check.results() == ["pass"]
            return

        during = refusal_of(check)
        after = refusal_of(check)

        assert (during.reason, during.abort_reason) == ("aborted", "state_changed")
        assert (after.reason, after.paths) == ("unstaged", ("artifact.txt",))

    @pytest.mark.parametrize(
        ("kind", "reason", "quoted"),
        [("unmerged-index", "state", "conflicted.txt"), ("corrupt-record", "record", "0001.json")],
    )
    def test_state_and_store_errors_become_refusals_with_fixed_phrases(
        self,
        make_check: Callable[..., CommitCheck],
        caplog: pytest.LogCaptureFixture,
        kind: str,
        reason: str,
        quoted: str,
    ) -> None:
        check = make_check()
        if kind == "unmerged-index":
            unmerge_a_path(check.repo)
        else:
            check.record_as_another_consumer()
            (key_directory,) = check.key_directories()
            (key_directory / "0001.json").unlink()
            (key_directory / "0001.json").write_text(f"{REFUSED_TEXT} is not json", encoding="utf-8")
        caplog.set_level(logging.WARNING, logger="devbench.verification.commit_check")

        refusal = refusal_of(check)

        assert refusal.reason == reason
        assert (refusal.key, refusal.result, refusal.abort_reason, refusal.log, refusal.paths) == (
            None,
            None,
            None,
            None,
            (),
        )
        assert quoted in caplog.text
        assert quoted not in str(refusal) + repr(refusal.__dict__)

    def test_a_tier_that_is_not_declared_and_a_checkout_that_is_not_a_repository_become_the_request_refusal(
        self, make_check: Callable[..., CommitCheck], tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        undeclared = make_check(commands=None)
        plain = tmp_path / "plain"
        plain.mkdir()
        not_a_repository = CommitCheck(plain, undeclared.workspace, make_check().config)
        caplog.set_level(logging.WARNING, logger="devbench.verification.commit_check")

        refusals = [refusal_of(undeclared), refusal_of(not_a_repository)]

        assert [refusal.reason for refusal in refusals] == ["request", "request"]
        assert all(str(refusal) == "request" for refusal in refusals)
        assert f"verification tier 'full' is not declared for {surfaces.REPO}" in caplog.text
        assert str(plain) in caplog.text
        assert str(plain) not in "".join(str(refusal) + repr(refusal.__dict__) for refusal in refusals)

    @pytest.mark.parametrize("path", ["state", "request"])
    def test_a_text_with_line_breaks_and_the_tag_reaches_the_log_as_one_escaped_line(
        self,
        make_check: Callable[..., CommitCheck],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        path: str,
    ) -> None:
        text = f"first line\n{constants.VERIFICATION_REFUSED_TAG} forged line\r\nlast line"
        if path == "state":

            def raising(request: object) -> None:
                raise CodeStateError(text)

            monkeypatch.setattr("devbench.verification.commit_check.keyed_state", raising)
        else:
            monkeypatch.setattr("devbench.verification.commit_check.build_request", lambda *args, **kwargs: text)
        caplog.set_level(logging.WARNING, logger="devbench.verification.commit_check")

        refusal = refusal_of(make_check())

        warnings = [
            record
            for record in caplog.records
            if record.name == "devbench.verification.commit_check" and record.levelno == logging.WARNING
        ]
        assert refusal.reason == path
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert message == f"verification before a commit: {text!r}"
        assert len(message.splitlines()) == 1

    def test_an_unmapped_error_propagates(self, make_check: Callable[..., CommitCheck], tmp_path: Path) -> None:
        unwritable = make_check()
        unwritable.workspace.mkdir()
        (unwritable.workspace / ".devbench").write_text("a file where the records directory goes\n", encoding="utf-8")
        crashing = CommitCheck(unwritable.repo, tmp_path / "other", unwritable.config)

        with pytest.raises(OSError):
            unwritable.call()
        with (
            mock.patch("devbench.verification.service.run_commands", side_effect=ValueError("the runner broke")),
            pytest.raises(ValueError, match="the runner broke"),
        ):
            crashing.call()

        assert crashing.results() == ["aborted"]

    def test_a_refusal_never_quotes_record_text(self, make_check: Callable[..., CommitCheck]) -> None:
        check = make_check(commands=("false",))
        check.record_as_another_consumer()
        forge_record_text(check)

        refusal = refusal_of(check)

        shown = str(refusal) + repr(refusal.__dict__)
        assert refusal.reason == "failed"
        assert REFUSED_TEXT not in shown
        assert "FORGED" not in shown

    def test_each_reason_has_its_fixed_phrase(self) -> None:
        assert constants.VERIFICATION_REFUSAL_PHRASES == EXPECTED_PHRASES
        assert constants.VERIFICATION_REFUSED_TAG == "[VERIFICATION_REFUSED]"
        assert constants.VERIFICATION_COMMIT_CHECK_UNIT_ID == "git-ops"

    def test_the_record_of_a_commit_time_run_carries_the_commit_check_label(
        self, make_check: Callable[..., CommitCheck]
    ) -> None:
        check = make_check()

        check.call()

        (key_directory,) = check.key_directories()
        (stored,) = check.store().read_all(key_directory.name)
        assert stored.record.unit_id == "git-ops"
        assert not (check.workspace / "backlog").exists()

    @pytest.mark.parametrize("verdict", ["passes", "refuses"])
    def test_the_check_leaves_the_real_index_and_the_work_tree_as_it_found_them(
        self, make_check: Callable[..., CommitCheck], verdict: str
    ) -> None:
        check = make_check()
        stage(check.repo, "staged.txt", "staged\n")
        if verdict == "refuses":
            (check.repo / "README.md").write_text("an edit that is not staged\n", encoding="utf-8")
        git_dir = Path(git(check.repo, "rev-parse", "--absolute-git-dir"))
        status_before = git(check.repo, "status", "--porcelain")
        index_before = (git_dir / "index").read_bytes()
        files_before = snapshot(check.repo, skip=".git")

        if verdict == "refuses":
            refusal_of(check)
        else:
            check.call()

        assert (git_dir / "index").read_bytes() == index_before
        assert snapshot(check.repo, skip=".git") == files_before
        assert git(check.repo, "status", "--porcelain") == status_before

    def test_sigterm_during_the_run_records_interrupted_and_restores_the_handler(
        self, make_check: Callable[..., CommitCheck]
    ) -> None:
        def unhandled(signum: int, frame: object) -> None:
            raise AssertionError("SIGTERM reached the process without the check's handler")

        previous = signal.signal(signal.SIGTERM, unhandled)
        try:
            records = make_check().workspace / constants.VERIFICATION_RECORDS_DIR_NAME
            # The key is not known when the command is written, so the command looks in every key directory of this
            # test's own records. It signals only once the marker of the run holds the group of this command, which the
            # runner writes inside the part that turns the signal into a record. It gives up after a bounded number of
            # polls and then fails, so a marker that never appears fails the assertion below instead of hanging.
            waits_for_the_marker = (
                f"n=0; while [ $n -lt {WAIT_LOOPS} ]; do "
                f"if grep -Eqs '\"process_group\": *[0-9]+' {records}/*/running.json; "
                f"then kill -TERM {os.getpid()}; sleep 30; exit 0; fi; "
                "sleep 0.02; n=$((n+1)); done; exit 1"
            )
            check = make_check(commands=(sh(waits_for_the_marker),), timeout=30)

            with bounded():
                refusal = refusal_of(check)

            assert signal.getsignal(signal.SIGTERM) is unhandled
        finally:
            signal.signal(signal.SIGTERM, previous)
        assert (refusal.reason, refusal.result, refusal.abort_reason) == ("aborted", "aborted", "interrupted")
        assert check.results() == ["aborted"]

    def test_the_check_runs_without_a_handler_off_the_main_thread(self, make_check: Callable[..., CommitCheck]) -> None:
        check = make_check()
        failures: list[BaseException] = []

        def run() -> None:
            try:
                check.call()
            except BaseException as exc:
                failures.append(exc)

        worker = threading.Thread(target=run)
        worker.start()
        worker.join(timeout=surfaces.CLI_TIMEOUT_SECONDS)

        assert not worker.is_alive()
        assert failures == []
        assert check.results() == ["pass"]


WIRED_REPO = "example-org/git-repo"
WIRED_BRANCH = "feature/x"
WIRED_PATH = "src/app.py"
WIRED_SIGNATURE = [
    ("self", "POSITIONAL_OR_KEYWORD", inspect.Parameter.empty),
    ("repo", "POSITIONAL_OR_KEYWORD", inspect.Parameter.empty),
    ("repo_path", "POSITIONAL_OR_KEYWORD", inspect.Parameter.empty),
    ("branch", "POSITIONAL_OR_KEYWORD", inspect.Parameter.empty),
    ("message", "POSITIONAL_OR_KEYWORD", inspect.Parameter.empty),
    ("manifest_files", "KEYWORD_ONLY", None),
    ("stage_all", "KEYWORD_ONLY", False),
]


def wired_service(monkeypatch: pytest.MonkeyPatch, *, status: str, check: Any = None) -> tuple[Any, list[str]]:
    """A ``GitOpsService`` whose git calls, check, staged scan and push are recorded in order and run nothing."""
    from devbench.github import git_ops

    events: list[str] = []
    service = git_ops.GitOpsService()

    def fake_git(args: list[str], cwd: Path, **kwargs: Any) -> tuple[int, str, str]:
        events.append("git " + " ".join(args))
        if args[:2] == ["rev-parse", "--abbrev-ref"]:
            return 0, f"{WIRED_BRANCH}\n", ""
        return (0, status, "") if args[0] == "status" else (0, "", "")

    def fake_run_command(command: list[str], **kwargs: Any) -> tuple[int, str, str]:
        events.append(" ".join(command))
        return 1, "", ""

    def recorded_check(repo: str, repo_path: Path) -> None:
        events.append(f"check {repo}")

    monkeypatch.setattr(service, "_git", fake_git)
    monkeypatch.setattr(service, "_require_verified_tree", check or recorded_check)
    monkeypatch.setattr(service, "_refuse_staged_secrets", lambda repo_path: events.append("scan"))
    monkeypatch.setattr(service, "push_branch", lambda repo, repo_path, branch: events.append("push"))
    monkeypatch.setattr(git_ops, "run_command", fake_run_command)
    return service, events


def commit_with(service: Any, method: str, tmp_path: Path, *, stage_all: bool = False) -> None:
    getattr(service, method)(
        WIRED_REPO,
        tmp_path,
        WIRED_BRANCH,
        "commit the unit",
        manifest_files=None if stage_all else [WIRED_PATH],
        stage_all=stage_all,
    )


class TestWiring:
    """Where ``GitOpsService`` asks the check: after the files are staged, before anything else is decided."""

    @pytest.mark.parametrize(
        ("method", "stage_all", "staging"),
        [
            ("commit_local", False, f"git add -- {WIRED_PATH}"),
            ("commit_and_push", False, f"git add -- {WIRED_PATH}"),
            ("commit_and_push", True, "git add -A"),
        ],
        ids=["commit-local", "commit-and-push", "finalize"],
    )
    def test_each_commit_method_checks_right_after_staging_and_before_the_status_probe(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, method: str, stage_all: bool, staging: str
    ) -> None:
        service, events = wired_service(monkeypatch, status=f"M {WIRED_PATH}")

        commit_with(service, method, tmp_path, stage_all=stage_all)

        at = events.index(f"check {WIRED_REPO}")
        assert events[at - 1] == staging
        assert events[at + 1] == "git status --porcelain"
        assert events.count(f"check {WIRED_REPO}") == 1

    @pytest.mark.parametrize("method", ["commit_local", "commit_and_push"])
    def test_a_refusal_stops_before_the_staged_scan_the_commit_and_the_push(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, method: str
    ) -> None:
        refusal = VerificationRefusal("failed")

        def refusing(repo: str, repo_path: Path) -> None:
            raise refusal

        service, events = wired_service(monkeypatch, status=f"M {WIRED_PATH}", check=refusing)

        with pytest.raises(VerificationRefusal) as raised:
            commit_with(service, method, tmp_path)

        assert raised.value is refusal
        assert "scan" not in events
        assert "push" not in events
        assert not any(event.startswith(("git commit", "git status")) for event in events)

    @pytest.mark.parametrize("method", ["commit_local", "commit_and_push"])
    def test_the_empty_status_path_is_checked_too(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, method: str
    ) -> None:
        service, events = wired_service(monkeypatch, status="")

        commit_with(service, method, tmp_path)

        at = events.index(f"check {WIRED_REPO}")
        assert events[at + 1] == "git status --porcelain"
        assert "scan" not in events
        assert ("push" in events) == (method == "commit_and_push")

    def test_the_commit_methods_keep_their_signatures(self) -> None:
        from devbench.github.git_ops import GitOpsService

        for method in (GitOpsService.commit_local, GitOpsService.commit_and_push):
            parameters = inspect.signature(method).parameters.values()
            assert [(p.name, p.kind.name, p.default) for p in parameters] == WIRED_SIGNATURE
            assert typing.get_type_hints(method)["return"] is type(None)

    def test_the_check_passes_the_names_of_the_git_operations_module(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from devbench import log_setup
        from devbench.config import BACKLOG_INDEX, BACKLOG_ROOT, RUNTIME_CONFIG, TEST_TIMEOUT, WORKSPACE_ROOT
        from devbench.github import git_ops

        given: dict[str, Any] = {}

        def recorded(repo: str, repo_path: Path, **names: Any) -> None:
            given.update(repo=repo, repo_path=repo_path, **names)

        monkeypatch.setattr(git_ops, "require_verified_tree", recorded)

        git_ops.GitOpsService()._require_verified_tree(WIRED_REPO, Path("a-checkout"))

        assert given == {
            "repo": WIRED_REPO,
            "repo_path": Path("a-checkout"),
            "runtime_config": RUNTIME_CONFIG,
            "workspace_root": WORKSPACE_ROOT,
            "backlog_root": BACKLOG_ROOT,
            "backlog_index": BACKLOG_INDEX,
            "log_file": log_setup._resolve_log_file,
            "default_timeout_seconds": TEST_TIMEOUT,
        }


MAPPED_UNIT = "E0-F1-S1-T1"
MAPPED_BRANCH = "feature/combined"
REFUSED_KEY = MADE_UP_KEY
FORGED_PATH = "a\n[VERIFICATION_REFUSED] forged"
REFUSED_LOG = f".devbench/verification-records/{REFUSED_KEY}0123456789ab0123456789ab0123456789ab0123456789ab/0001.log"
UNSTAGED_HINT = "remove the paths, ignore them in a local exclude file or declare verification.exclude"
REFETCH_HINT = "run-verification {unit} --tier full --no-cache runs it again"
RUNNING_HINT = "another caller's run of this code state had not finished when the wait ended; call again to wait for it"
DRIFT_HINT = "a command rewrote tracked files or created unignored files: ignore them or declare verification.exclude"
REFUSALS = {
    "request": VerificationRefusal("request"),
    "state": VerificationRefusal("state"),
    "record": VerificationRefusal("record"),
    "unstaged": VerificationRefusal("unstaged", key=REFUSED_KEY, paths=["a.py", "b c.py"]),
    "moved": VerificationRefusal("moved", key=REFUSED_KEY),
    "failed": VerificationRefusal("failed", key=REFUSED_KEY, result="fail", log=REFUSED_LOG),
    "aborted": VerificationRefusal(
        "aborted", key=REFUSED_KEY, result="aborted", abort_reason="timeout", log=REFUSED_LOG
    ),
    "drifted": VerificationRefusal(
        "aborted", key=REFUSED_KEY, result="aborted", abort_reason="state_changed", log=REFUSED_LOG
    ),
    "running": VerificationRefusal("running", key=REFUSED_KEY),
    "forged-path": VerificationRefusal("unstaged", key=REFUSED_KEY, paths=[FORGED_PATH]),
}
EXPECTED_MESSAGES = {
    "request": "[VERIFICATION_REFUSED] verification could not be set up for this repository",
    "state": "[VERIFICATION_REFUSED] the code state could not be computed",
    "record": "[VERIFICATION_REFUSED] a record of this code state could not be read",
    "unstaged": (
        "[VERIFICATION_REFUSED] the staged tree is not the tree that was verified: these paths differ: "
        f'key={REFUSED_KEY} paths=["a.py", "b c.py"]. hint: {UNSTAGED_HINT}'
    ),
    "moved": f"[VERIFICATION_REFUSED] the code state changed while the record was being made: key={REFUSED_KEY}",
    "failed": (
        f"[VERIFICATION_REFUSED] the full tier failed for this tree: key={REFUSED_KEY} result=fail log={REFUSED_LOG}. "
        f"hint: {REFETCH_HINT}"
    ),
    "aborted": (
        "[VERIFICATION_REFUSED] the run of the full tier for this tree was aborted: "
        f"key={REFUSED_KEY} result=aborted abort_reason=timeout log={REFUSED_LOG}. hint: {REFETCH_HINT}"
    ),
    "drifted": (
        "[VERIFICATION_REFUSED] the run of the full tier for this tree was aborted: "
        f"key={REFUSED_KEY} result=aborted abort_reason=state_changed log={REFUSED_LOG}. hint: {DRIFT_HINT}"
    ),
    "running": (
        "[VERIFICATION_REFUSED] another run of the full tier for this tree had not finished when the wait ended: "
        f"key={REFUSED_KEY}. hint: {RUNNING_HINT}"
    ),
    "forged-path": (
        "[VERIFICATION_REFUSED] the staged tree is not the tree that was verified: these paths differ: "
        f'key={REFUSED_KEY} paths=["a\\n[VERIFICATION_REFUSED] forged"]. hint: {UNSTAGED_HINT}'
    ),
}
COMMANDS = ("deferred", "standard", "finalize")


def seeded_unit_file(tmp_path: Path) -> Path:
    unit_file = tmp_path / f"{MAPPED_UNIT}.md"
    unit_file.write_text(
        f"# {MAPPED_UNIT}: Test Task\n\n## Status: in-progress\n\n"
        "## Changes Manifest\n\n| File | Change |\n|------|--------|\n| `src/foo.py` | modify |\n\n## Comments\n",
        encoding="utf-8",
    )
    return unit_file


def mapped_unit(status: WorkUnitStatus = WorkUnitStatus.IN_PROGRESS, unit_id: str = MAPPED_UNIT) -> WorkUnit:
    return WorkUnit(
        id=unit_id,
        title="Test Task",
        status=status,
        unit_type=WorkUnitType.TASK,
        file_path=Path(f"backlog/{unit_id}.md"),
        repo="example-org/git-repo",
        dependencies=[],
    )


def run_mapped_command(command: str, tmp_path: Path, mock_ops: MagicMock, unit_file: Path | None) -> int:
    """Run ``git-ops`` (deferred or standard mode) or ``git-ops-finalize`` against ``mock_ops``, as the tests of the
    secret scan outcomes do."""
    units = [mapped_unit()] if command != "finalize" else [mapped_unit(WorkUnitStatus.IN_REVIEW)]
    parser = MagicMock()
    parser.parse_index.return_value = units
    deferred = command != "standard"
    with (
        mock.patch("devbench.cli.BacklogParser", return_value=parser),
        mock.patch("devbench.cli._resolve_unit_file", return_value=unit_file),
        mock.patch("devbench.backlog.manifest.assert_staged_matches_manifest"),
        mock.patch("devbench.cli.REPO_LOCAL_PATHS", {"example-org/git-repo": tmp_path}),
        mock.patch("devbench.cli.WORKSPACE_ROOT", tmp_path),
        mock.patch("devbench.config.DEFER_PR", deferred),
        mock.patch("devbench.config.SINGLE_BRANCH", MAPPED_BRANCH if deferred else None),
        mock.patch("devbench.cli.UPDATE_SUBMODULE", False),
        mock.patch("devbench.github.git_ops.GitOpsService", return_value=mock_ops),
    ):
        if command == "finalize":
            return cli.cmd_git_ops_finalize("example-org/git-repo")
        return cli.cmd_git_ops(MAPPED_UNIT)


def failing(command: str, error: Exception) -> MagicMock:
    """A service whose commit method for ``command`` raises ``error``."""
    mock_ops = MagicMock()
    method = mock_ops.commit_local if command == "deferred" else mock_ops.commit_and_push
    method.side_effect = error
    return mock_ops


class TestCommandMapping:
    """``git-ops`` and ``git-ops-finalize`` turn a refusal into exit 1, a message on stderr and an audit comment."""

    @pytest.mark.parametrize("command", COMMANDS)
    @pytest.mark.parametrize("name", REFUSALS)
    def test_each_refusal_exits_1_with_its_message_in_stderr_the_unit_file_and_the_log(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        caplog: pytest.LogCaptureFixture,
        command: str,
        name: str,
    ) -> None:
        unit_file = seeded_unit_file(tmp_path)
        mock_ops = failing(command, REFUSALS[name])
        caplog.set_level(logging.WARNING, logger="devbench.cli")
        unit = "<unit-id>" if command == "finalize" else MAPPED_UNIT
        expected = EXPECTED_MESSAGES[name].replace(REFETCH_HINT, REFETCH_HINT.format(unit=unit))

        rc = run_mapped_command(command, tmp_path, mock_ops, unit_file)

        captured = capsys.readouterr()
        assert rc == 1
        assert captured.err == expected + "\n"
        assert captured.out == ""
        assert captured.err.startswith(constants.VERIFICATION_REFUSED_TAG)
        assert len(captured.err.splitlines()) == 1
        assert f"[agent/git_ops] {expected}" in unit_file.read_text(encoding="utf-8")
        assert [(record.levelno, record.getMessage()) for record in caplog.records if expected in record.message] == [
            (logging.WARNING, expected)
        ]
        mock_ops.create_pr.assert_not_called()

    @pytest.mark.parametrize("command", COMMANDS)
    def test_a_path_with_a_line_break_and_the_tag_is_written_as_json_on_one_line(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
    ) -> None:
        unit_file = seeded_unit_file(tmp_path)

        run_mapped_command(command, tmp_path, failing(command, REFUSALS["forged-path"]), unit_file)

        shown = capsys.readouterr().err
        assert len(shown.splitlines()) == 1
        assert shown.startswith(constants.VERIFICATION_REFUSED_TAG)
        assert f"paths={json.dumps([FORGED_PATH])}" in shown
        assert "\n" not in shown.rstrip("\n")
        assert shown.count(constants.VERIFICATION_REFUSED_TAG) == 2
        audit = [line for line in unit_file.read_text(encoding="utf-8").splitlines() if line.endswith(shown.rstrip())]
        assert len(audit) == 1
        assert "[agent/git_ops]" in audit[0]

    def test_the_finalize_refusal_reaches_stderr_when_no_unit_is_active(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        mock_ops = failing("finalize", REFUSALS["unstaged"])

        rc = run_mapped_command("finalize", tmp_path, mock_ops, None)

        assert rc == 1
        assert capsys.readouterr().err == EXPECTED_MESSAGES["unstaged"] + "\n"

    @pytest.mark.parametrize("command", COMMANDS)
    def test_another_runtime_error_is_not_caught_by_the_new_clause(self, tmp_path: Path, command: str) -> None:
        mock_ops = failing(command, RuntimeError("Branch assertion failed"))

        with pytest.raises(RuntimeError, match="Branch assertion failed"):
            run_mapped_command(command, tmp_path, mock_ops, seeded_unit_file(tmp_path))

        assert "[VERIFICATION_REFUSED]" not in (tmp_path / f"{MAPPED_UNIT}.md").read_text(encoding="utf-8")

    def test_the_secret_outcomes_are_still_mapped_as_before(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from devbench.secret_scan import Finding, SecretFindings, SecretScanError

        findings = SecretFindings([Finding("github-pat", "src/a.py", 2, None, "pr-text")], "pr-text")
        standard = MagicMock()
        standard.create_pr.side_effect = findings
        standard_rc = run_mapped_command("standard", tmp_path, standard, seeded_unit_file(tmp_path))
        standard_err = capsys.readouterr().err
        finalize = failing("finalize", SecretScanError("gitleaks scanned 0 commit(s) but 2 were expected"))
        finalize_rc = run_mapped_command("finalize", tmp_path, finalize, seeded_unit_file(tmp_path))
        finalize_err = capsys.readouterr().err

        assert (standard_rc, finalize_rc) == (1, 1)
        assert "[SECRET_SCAN_BLOCKED] source=pr-text: github-pat src/a.py:2" in standard_err
        assert "[SECRET_SCAN_ERROR] secret scan failed: gitleaks scanned 0 commit(s)" in finalize_err
        assert "[VERIFICATION_REFUSED]" not in standard_err + finalize_err

    def test_a_refusal_made_from_a_forged_record_carries_none_of_its_text(
        self, make_check: Callable[..., CommitCheck], capsys: pytest.CaptureFixture[str]
    ) -> None:
        check = make_check(commands=("false",))
        check.record_as_another_consumer()
        forge_record_text(check)

        rc = cli._report_verification_refusal(refusal_of(check), None, MAPPED_UNIT)

        shown = capsys.readouterr().err
        assert rc == 1
        assert shown.startswith("[VERIFICATION_REFUSED] the full tier failed for this tree: key=")
        assert "FORGED" not in shown
