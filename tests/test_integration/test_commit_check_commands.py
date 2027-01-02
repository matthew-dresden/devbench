"""``git-ops`` and ``run-tests`` as real processes on a seeded workspace, with the check before a commit enabled.

The unit's repository is a clone of a bare origin and the workspace is configured by a ``verification`` section.
Every wait is on a file that a process writes before the step that depends on it, with a bound that fails the test, so
a missing file ends the wait with a failure and cannot hang it: ``wait_until_exists`` stops after ``WAIT_SECONDS``,
``wait_for`` inside the tier command stops after ``WAIT_LOOPS`` polls and fails the command, and ``run`` and
``communicate`` stop after twice ``WAIT_SECONDS``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from suite_support import scrubbed_child_env
from test_integration.conftest import UNIT_ID, SeededWorkspace, git
from test_verification.conftest import (
    ANNOUNCE_THE_LOCK_THEN_RUN_THE_CLI,
    ARRIVAL_ENVIRONMENT_VARIABLE,
    WAIT_SECONDS,
    executions,
    running,
    sh,
    verification_section,
    wait_for,
    wait_until_exists,
)
from test_verification.surfaces import GOLDENS_DIR

from devbench.constants import VERIFICATION_REFUSED_TAG

TIER_TIMEOUT_SECONDS = 60
DEFERRED_JSON = {"unit_id": UNIT_ID, "mode": "deferred", "branch": "feat/combined"}


@pytest.fixture
def workspace(seed_workspace: Callable[..., SeededWorkspace], pinned_scanner: Path) -> Callable[[str], SeededWorkspace]:
    """A single-branch deferred workspace whose ``full`` tier runs the command given, with ``src/app.py`` staged."""

    def seed(command: str) -> SeededWorkspace:
        seeded = seed_workspace(mode="single-branch")
        config = seeded.root / "backlog" / "config" / "devbench.yaml"
        section = verification_section(enabled=True, full=[command], fast=None, timeout=TIER_TIMEOUT_SECONDS)
        config.write_text(config.read_text(encoding="utf-8") + section, encoding="utf-8")
        seeded.stage("src/app.py", "print('the unit')\n")
        return seeded

    return seed


def run(seeded: SeededWorkspace, *args: str) -> subprocess.CompletedProcess[str]:
    """Run ``devbench <args>`` to its end; a process that outlives the bound fails the test instead of hanging it."""
    return subprocess.run(
        [sys.executable, "-m", "devbench", *args],
        capture_output=True,
        text=True,
        env=scrubbed_child_env(seeded.env),
        cwd=seeded.root,
        check=False,
        timeout=WAIT_SECONDS * 2,
    )


def start(seeded: SeededWorkspace, *args: str, arrived: Path | None = None) -> subprocess.Popen[str]:
    """Start ``devbench <args>``; with ``arrived``, the process creates that file when it reaches the lock."""
    env = scrubbed_child_env(seeded.env)
    command = [sys.executable, "-m", "devbench", *args]
    if arrived is not None:
        env[ARRIVAL_ENVIRONMENT_VARIABLE] = str(arrived)
        command = [sys.executable, "-c", ANNOUNCE_THE_LOCK_THEN_RUN_THE_CLI, *args]
    return subprocess.Popen(
        command, env=env, cwd=seeded.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )


def records(seeded: SeededWorkspace) -> list[Path]:
    directory = seeded.root / ".devbench" / "verification-records"
    return sorted(directory.glob("*/0*.json")) if directory.is_dir() else []


@pytest.mark.integration
class TestTheCommandsEnforceTheRecord:
    def test_git_ops_with_a_failing_tier_exits_1_with_the_tag_and_an_audit_comment_and_commits_nothing(
        self, workspace: Callable[[str], SeededWorkspace], tmp_path: Path
    ) -> None:
        counter = tmp_path / "counter"
        seeded = workspace(sh(f"echo run >> {counter}; exit 1"))
        head = git(seeded.clone, "rev-parse", "HEAD")

        result = run(seeded, "git-ops", UNIT_ID)

        assert result.returncode == 1, result.stdout + result.stderr
        assert result.stdout == ""
        refusal = [line for line in result.stderr.splitlines() if line.startswith(VERIFICATION_REFUSED_TAG)]
        assert len(refusal) == 1
        assert f"{refusal[0]}" in seeded.comments
        assert "the full tier failed for this tree" in refusal[0]
        assert "result=fail" in refusal[0]
        assert f"[agent/git_ops] {refusal[0]}" in seeded.comments
        assert git(seeded.clone, "rev-parse", "HEAD") == head
        assert executions(counter) == 1
        assert len(records(seeded)) == 1

    def test_git_ops_with_a_passing_tier_commits_prints_the_same_line_as_with_the_feature_off_and_leaves_a_record(
        self, workspace: Callable[[str], SeededWorkspace], tmp_path: Path
    ) -> None:
        counter = tmp_path / "counter"
        seeded = workspace(sh(f"echo run >> {counter}"))
        head = git(seeded.clone, "rev-parse", "HEAD")

        result = run(seeded, "git-ops", UNIT_ID)

        assert result.returncode == 0, result.stdout + result.stderr
        printed = json.loads(result.stdout)
        assert printed.pop("push") == "ok"
        assert printed == DEFERRED_JSON
        golden = (GOLDENS_DIR / "git-ops-deferred.txt").read_text(encoding="utf-8")
        golden_lines = [json.loads(line) for line in golden.splitlines() if line.startswith("{")]
        assert [{key: value for key, value in line.items() if key != "push"} for line in golden_lines] == [printed]
        assert git(seeded.clone, "rev-parse", "HEAD") != head
        assert git(seeded.clone, "log", "-1", "--format=%s") == f"{UNIT_ID}: Sample Task"
        assert executions(counter) == 1
        assert len(records(seeded)) == 1

    def test_git_ops_arriving_while_run_tests_holds_the_tier_shares_that_run_and_commits_after_it(
        self, workspace: Callable[[str], SeededWorkspace], tmp_path: Path
    ) -> None:
        counter, started, release, arrived = (tmp_path / name for name in ("counter", "started", "release", "arrived"))
        seeded = workspace(sh(f"echo run >> {counter}; touch {started}; {wait_for(release)}"))
        head = git(seeded.clone, "rev-parse", "HEAD")
        reader = start(seeded, "run-tests", UNIT_ID)
        with running(reader):
            wait_until_exists(started)
            committer = start(seeded, "git-ops", UNIT_ID, arrived=arrived)
            with running(committer):
                wait_until_exists(arrived)
                assert executions(counter) == 1
                assert git(seeded.clone, "rev-parse", "HEAD") == head
                release.touch()
                reader_output = reader.communicate(timeout=WAIT_SECONDS * 2)
                committer_output = committer.communicate(timeout=WAIT_SECONDS * 2)

        assert (reader.returncode, committer.returncode) == (0, 0), reader_output + committer_output
        assert executions(counter) == 1
        assert len(records(seeded)) == 1
        assert git(seeded.clone, "log", "-1", "--format=%s") == f"{UNIT_ID}: Sample Task"
