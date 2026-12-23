"""Unit tests for the guard-destructive-git PreToolUse hook script.

Spec 2 FR-13: agents never push. The hook refuses every ``git ... push`` and no environment
variable lifts that rule. The destructive-command rules that existed before keep working,
including their operator override.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT_PATH = (
    Path(__file__).parent.parent.parent / "plugin" / "devbench-orchestrate" / "scripts" / "guard-destructive-git.sh"
)
OVERRIDE = "DEVBENCH_ALLOW_DESTRUCTIVE_GIT"
PUSH_MESSAGE = (
    "Agents never push. Pushes belong to `uv run --locked devbench git-ops <id>`, which scans every push for secrets."
)


def _run_hook(command: str, *, override: bool = False) -> subprocess.CompletedProcess[str]:
    """Invoke the hook with a PreToolUse Bash payload, with or without the operator override set."""
    env = {k: v for k, v in os.environ.items() if k not in ("DEVBENCH_WORKSPACE_ROOT", "DEVBENCH_LOG_FILE", OVERRIDE)}
    if override:
        env[OVERRIDE] = "1"
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    return subprocess.run(
        ["bash", str(SCRIPT_PATH)], input=json.dumps(payload), capture_output=True, text=True, env=env, check=False
    )


PUSH_COMMANDS = [
    pytest.param("git push", id="bare"),
    pytest.param("git push origin main", id="with-remote-and-branch"),
    pytest.param("git -C repo push", id="after-dash-C"),
    pytest.param("git -c a=b push --tags", id="after-dash-c-with-flag"),
    pytest.param("cd x && git push", id="after-and"),
    pytest.param("true; git push", id="after-semicolon"),
    pytest.param("false || git push", id="after-or"),
    pytest.param("echo hi | git push", id="after-pipe"),
    pytest.param("(git push)", id="in-a-subshell"),
    pytest.param("git push;ls", id="followed-by-a-semicolon"),
    pytest.param("git --no-pager push", id="after-a-bare-global-option"),
    pytest.param('git -C "my repo" push', id="after-a-quoted-directory"),
    pytest.param("git --git-dir=x push", id="after-an-equals-option"),
    pytest.param("git push --force origin main", id="force-push"),
    pytest.param("git push -f", id="short-force-push"),
    pytest.param("FOO=1 git push", id="after-an-env-assignment"),
    pytest.param("sudo git push", id="after-sudo"),
    pytest.param("git status && git push origin HEAD", id="after-a-harmless-command"),
    pytest.param("git reset --hard && git push", id="together-with-an-overridable-rule"),
]

ALLOWED_COMMANDS = [
    pytest.param("git status", id="status"),
    pytest.param("git log --oneline", id="log"),
    pytest.param("uv run --locked devbench git-ops E1-F1-S1-T1", id="devbench-git-ops"),
    pytest.param('echo "git push later"', id="quoted-mention"),
    pytest.param("git stash push -m wip", id="stash-push-uploads-nothing"),
    pytest.param("git log --grep push", id="push-as-an-argument"),
    pytest.param("git config remote.origin.pushurl x", id="pushurl-setting"),
    pytest.param("git pushd", id="longer-word"),
    pytest.param("ls -la", id="no-git-at-all"),
    pytest.param("", id="empty-command"),
]


@pytest.mark.unit
class TestScriptExists:
    def test_script_exists_and_is_executable(self) -> None:
        assert SCRIPT_PATH.exists(), f"Script not found at {SCRIPT_PATH}"
        assert os.access(SCRIPT_PATH, os.X_OK), f"Script is not executable: {SCRIPT_PATH}"


@pytest.mark.unit
class TestAgentsNeverPush:
    @pytest.mark.parametrize("override", [False, True], ids=["no-override", "override-set"])
    @pytest.mark.parametrize("command", PUSH_COMMANDS)
    def test_every_push_is_refused_even_with_the_operator_override(self, command: str, override: bool) -> None:
        result = _run_hook(command, override=override)

        assert result.returncode == 2, result.stderr
        assert PUSH_MESSAGE in result.stderr
        assert "BLOCKED -- git push is forbidden" in result.stderr
        assert f"{OVERRIDE}=1 does not lift this rule" in result.stderr
        assert "ALLOWED" not in result.stderr

    @pytest.mark.parametrize("override", [False, True], ids=["no-override", "override-set"])
    @pytest.mark.parametrize("command", ALLOWED_COMMANDS)
    def test_commands_that_are_not_a_push_are_allowed(self, command: str, override: bool) -> None:
        result = _run_hook(command, override=override)

        assert result.returncode == 0, result.stderr
        assert "BLOCKED" not in result.stderr

    def test_the_refusal_names_the_command_it_blocked(self) -> None:
        result = _run_hook("git -C repo push origin main")

        assert "Command: git -C repo push origin main" in result.stderr


@pytest.mark.unit
class TestExistingRulesStayOverridable:
    """The rules that predate FR-13 behave as before: refused, and liftable by the operator."""

    @pytest.mark.parametrize(
        ("command", "name"),
        [
            pytest.param("git reset --hard", "git reset --hard", id="reset-hard"),
            pytest.param("git clean -fd", "git clean -f", id="clean"),
            pytest.param("git branch -D feature", "git branch -D", id="branch-delete"),
            pytest.param("git commit --amend", "git commit --amend", id="amend"),
            pytest.param("git rebase -i HEAD~2", "git rebase -i", id="interactive-rebase"),
            pytest.param("git stash push -f", "git push --force", id="force-flag-on-a-non-push-form"),
        ],
    )
    def test_refused_without_the_override_and_allowed_with_it(self, command: str, name: str) -> None:
        refused = _run_hook(command)
        allowed = _run_hook(command, override=True)

        assert refused.returncode == 2
        assert f"BLOCKED -- {name} is forbidden" in refused.stderr
        assert f"Override: only an operator may set {OVERRIDE}=1" in refused.stderr
        assert allowed.returncode == 0
        assert f"ALLOWED via {OVERRIDE}=1 (matched {name})" in allowed.stderr

    def test_the_force_push_rule_is_still_in_the_table(self) -> None:
        assert "'git push --force'" in SCRIPT_PATH.read_text(encoding="utf-8")
