"""Unit tests for the guard-work-unit-write PreToolUse hook script."""

from __future__ import annotations

import itertools
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

SCRIPT_PATH = (
    Path(__file__).parent.parent.parent / "plugin" / "devbench-orchestrate" / "scripts" / "guard-work-unit-write.sh"
)

# Bash 4 constructs that stock macOS Bash (3.2) does not have.
BASH_4_CONSTRUCTS = (
    r"declare\s+-A",
    r"\bmapfile\b",
    r"\breadarray\b",
    r"\$\{[^}]*,,[^}]*\}",
    r"\$\{[^}]*\^\^[^}]*\}",
    r"&>>",
    r"\[\[\s+-v\s",
    r"\|&",
    r"\blocal\s+-n\b",
    r"\bcoproc\b",
)
HEADER_FRAGMENTS = {
    "the scope": (
        "the work-unit tree, for an absolute target, is that workspace's own <root>/backlog/ directory and nothing else"
    ),
    "the legacy match": (
        "When DEVBENCH_WORKSPACE_ROOT is unset, empty or only slashes, the hook cannot know the workspace, "
        "so it matches any path component named backlog, as it always did"
    ),
    "the normalisation and its limits": (
        "without python3 the path is matched as given. Symlinks in the target are not resolved"
    ),
}


def _run_hook(
    payload: dict,
    extra_env: dict | None = None,
) -> subprocess.CompletedProcess:
    """Invoke the hook script with the given JSON payload on stdin."""
    # these vars at source time (AC-197-9) and all hooks source _hook_lib.sh.
    env = {k: v for k, v in os.environ.items() if k not in ("DEVBENCH_WORKSPACE_ROOT", "DEVBENCH_LOG_FILE")}
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(SCRIPT_PATH)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
    )


def _make_write_payload(file_path: str) -> dict:
    """Build a minimal PreToolUse Write hook payload."""
    return {
        "tool_name": "Write",
        "tool_input": {"file_path": file_path},
    }


def _make_edit_payload(file_path: str) -> dict:
    """Build a minimal PreToolUse Edit hook payload."""
    return {
        "tool_name": "Edit",
        "tool_input": {"file_path": file_path},
    }


@pytest.mark.unit
class TestGuardWorkUnitWriteHook:
    """Tests for guard-work-unit-write.sh PreToolUse hook."""

    # ------------------------------------------------------------------ AC-1

    def test_script_exists_and_is_executable(self) -> None:
        """AC-1: The script must exist and be executable."""
        assert SCRIPT_PATH.exists(), f"Script not found at {SCRIPT_PATH}"
        assert os.access(SCRIPT_PATH, os.X_OK), f"Script is not executable: {SCRIPT_PATH}"

    # ------------------------------------------------------------------ AC-2: blocks work unit .md writes

    @pytest.mark.parametrize(
        "file_path",
        [
            "/workspace/backlog/E201-deterministic-hooks/E201-F1-S4-guard-work-unit-write/E201-F1-S4-T1.md",
            "/workspace/backlog/E100-feature/E100-F1-S1/E100-F1-S1-T1.md",
            "/home/user/project/backlog/some-epic/some-feature/some-story/T1.md",
            "backlog/E201-F1-S4-T1.md",
            "backlog/some/nested/path/work-unit.md",
        ],
    )
    def test_write_to_work_unit_md_is_blocked(self, file_path: str) -> None:
        """AC-2: Writing to a work unit .md file in backlog/ is blocked with exit 2."""
        payload = _make_write_payload(file_path)
        result = _run_hook(payload)
        assert result.returncode == 2, (
            f"Expected exit 2 for Write to '{file_path}', got {result.returncode}. stderr: {result.stderr}"
        )
        assert "guard-work-unit-write" in result.stderr

    @pytest.mark.parametrize(
        "file_path",
        [
            "/workspace/backlog/E201-deterministic-hooks/E201-F1-S4-guard-work-unit-write/E201-F1-S4-T1.md",
            "backlog/E100-F1-S1-T1.md",
            "backlog/epic/feature/story/task.md",
        ],
    )
    def test_edit_to_work_unit_md_is_blocked(self, file_path: str) -> None:
        """AC-2: Editing a work unit .md file in backlog/ is blocked with exit 2."""
        payload = _make_edit_payload(file_path)
        result = _run_hook(payload)
        assert result.returncode == 2, (
            f"Expected exit 2 for Edit to '{file_path}', got {result.returncode}. stderr: {result.stderr}"
        )
        assert "guard-work-unit-write" in result.stderr

    def test_blocked_message_is_actionable(self) -> None:
        """AC-2: Error message must be clear and actionable."""
        payload = _make_write_payload("backlog/E201-F1-S4-T1.md")
        result = _run_hook(payload)
        assert result.returncode == 2
        stderr_lower = result.stderr.lower()
        assert any(word in stderr_lower for word in ["backlog", "work unit", "orchestrate", "blocked"]), (
            f"Error message not actionable: {result.stderr}"
        )

    # ------------------------------------------------------------------ AC-3: non-backlog paths are allowed

    @pytest.mark.parametrize(
        "file_path",
        [
            "/workspace/src/main.py",
            "src/devbench/config.py",
            "tests/unit/test_something.py",
            "README.md",
            "docs/architecture.md",
            "/home/user/plugin/devbench-orchestrate/scripts/guard-bash.sh",
            "plugin/devbench-orchestrate/hooks/hooks.json",
        ],
    )
    def test_non_backlog_file_paths_are_allowed(self, file_path: str) -> None:
        """AC-3: Non-backlog file paths exit 0 (allowed).

        BACKLOG.md is intentionally NOT in this list: db-303 (E12-F1-S2-T1,
        spec 4.A / FR-16) flipped the previously-unconditional BACKLOG.md
        carve-out to block-by-default (escape hatch:
        DEVBENCH_ALLOW_BACKLOG_EDIT=1). See
        ``tests/test_plugin/test_guard_backlog_write.py`` for the dedicated
        BACKLOG.md block/override coverage.
        """
        payload = _make_write_payload(file_path)
        result = _run_hook(payload)
        assert result.returncode == 0, (
            f"Expected exit 0 for Write to '{file_path}', got {result.returncode}. stderr: {result.stderr}"
        )

    def test_backlog_non_md_file_is_allowed(self) -> None:
        """AC-3: Non-.md files under backlog/ are not blocked (only .md work units are)."""
        payload = _make_write_payload("backlog/some-output.json")
        result = _run_hook(payload)
        assert result.returncode == 0, (
            f"Expected exit 0 for non-.md file under backlog/, got {result.returncode}. stderr: {result.stderr}"
        )

    def test_empty_file_path_is_allowed(self) -> None:
        """AC-3: Missing file_path does not crash the hook."""
        payload = {"tool_name": "Write", "tool_input": {}}
        result = _run_hook(payload)
        assert result.returncode == 0

    def test_write_to_config_yaml_in_backlog_is_allowed(self) -> None:
        """AC-3: YAML config files in backlog/ are not work unit .md files and are allowed."""
        payload = _make_write_payload("backlog/config/devbench.yaml")
        result = _run_hook(payload)
        assert result.returncode == 0

    def test_write_to_agent_instructions_in_backlog_config_is_allowed(self) -> None:
        """AC-3: AGENT-INSTRUCTIONS.md in backlog/config/ is not a work unit and is allowed."""
        payload = _make_write_payload("backlog/config/AGENT-INSTRUCTIONS.md")
        result = _run_hook(payload)
        assert result.returncode == 0


@pytest.mark.unit
class TestGuardWorkUnitWriteContentValidation:
    """Tests for rule-10 (em-dash) and rule-11 (checkout_directory prefix) content checks."""

    def test_em_dash_in_content_rejected_with_exit_2(self) -> None:
        """Rule 10: content containing U+2014 is rejected with exit 2."""
        content = "## Changes Manifest\n| `src/foo—bar.py` | fix |\n"
        payload = {
            "tool_name": "Write",
            "tool_input": {
                "file_path": "backlog/E1-F1-S1-T1.md",
                "content": content,
            },
        }
        result = _run_hook(payload)
        assert result.returncode == 2, (
            f"Expected exit 2 for em-dash content, got {result.returncode}. stderr: {result.stderr}"
        )
        assert "rule 10" in result.stderr

    def test_checkout_directory_prefix_in_manifest_row_rejected(self, tmp_path: Path) -> None:
        """Rule 11: a Changes Manifest row prefixed with checkout_directory is rejected."""
        yaml_content = "repos:\n  org/examplepm:\n    checkout_directory: examplepm\n"
        config_dir = tmp_path / "backlog" / "config"
        config_dir.mkdir(parents=True)
        (config_dir / "devbench.yaml").write_text(yaml_content)

        content = "## Changes Manifest\n| `examplepm/src/foo.py` | add feature |\n"
        payload = {
            "tool_name": "Write",
            "tool_input": {
                "file_path": "backlog/E1-F1-S1-T2.md",
                "content": content,
            },
        }
        result = _run_hook(payload, extra_env={"DEVBENCH_WORKSPACE_ROOT": str(tmp_path)})
        assert result.returncode == 2, (
            f"Expected exit 2 for checkout_directory prefix content, got {result.returncode}. stderr: {result.stderr}"
        )
        assert "rule 11" in result.stderr

    def test_missing_pyyaml_fails_loudly_with_install_hint(self, tmp_path: Path) -> None:
        """Rule 11 precondition: when the hook's python3 cannot import PyYAML the
        hook must block (exit 2) and name the fix (make install / pip --user
        pyyaml) instead of dying on the heredoc's `import yaml` with a
        traceback and exit 1 -- which Claude Code treats as a NON-blocking hook
        error, silently skipping Rule 11. Simulated portably by shadowing
        `yaml` with a PYTHONPATH package that raises ImportError."""
        yaml_content = "repos:\n  org/examplepm:\n    checkout_directory: examplepm\n"
        config_dir = tmp_path / "backlog" / "config"
        config_dir.mkdir(parents=True)
        (config_dir / "devbench.yaml").write_text(yaml_content)
        shadow = tmp_path / "no-yaml-shim" / "yaml"
        shadow.mkdir(parents=True)
        (shadow / "__init__.py").write_text("raise ImportError('PyYAML deliberately unavailable in this test')\n")

        content = "## Changes Manifest\n| `examplepm/src/foo.py` | add feature |\n"
        payload = {
            "tool_name": "Write",
            "tool_input": {
                "file_path": "backlog/E1-F1-S1-T2.md",
                "content": content,
            },
        }
        result = _run_hook(
            payload,
            extra_env={"DEVBENCH_WORKSPACE_ROOT": str(tmp_path), "PYTHONPATH": str(shadow.parent)},
        )
        assert result.returncode == 2, (
            f"Expected exit 2 (blocked, loud) when PyYAML is missing, got {result.returncode}. stderr: {result.stderr}"
        )
        assert "needs PyYAML" in result.stderr
        assert "make -C <devbench-checkout> install" in result.stderr
        assert "Traceback" not in result.stderr

    def test_valid_content_and_manifest_paths_pass(self) -> None:
        """Content with no em-dashes and repo-relative paths exits 0 (path-based block still applies)."""
        content = "## Changes Manifest\n| `src/foo.py` | add feature |\n"
        payload = {
            "tool_name": "Write",
            "tool_input": {
                "file_path": "backlog/E1-F1-S1-T3.md",
                "content": content,
            },
        }
        # This should still exit 2 due to the path-based block (work unit .md),
        # but the content checks must NOT fire before the path block.
        result = _run_hook(payload)
        assert result.returncode == 2
        assert "rule 10" not in result.stderr
        assert "rule 11" not in result.stderr
        assert "guard-work-unit-write" in result.stderr


@pytest.mark.unit
class TestGuardWorkUnitWriteOrchestratorBypass:
    """Issue #160: DEVBENCH_AGENT_ROLE=orchestrator allows corrective edits
    on backlog/**/*.md while content rules (rule 10 + rule 11) still fire.
    Executor-role and missing-role still BLOCK (preserves the original
    safety guarantee)."""

    def test_orchestrator_role_allows_clean_content(self) -> None:
        """ALLOW: clean content + orchestrator role -> exit 0 (no block)."""
        content = "## Changes Manifest\n| `src/foo.py` | add feature |\n"
        payload = {
            "tool_name": "Write",
            "tool_input": {
                "file_path": "backlog/E1-F1-S1-T1.md",
                "content": content,
            },
        }
        result = _run_hook(payload, extra_env={"DEVBENCH_AGENT_ROLE": "orchestrator"})
        assert result.returncode == 0, (
            f"Expected exit 0 for orchestrator-role + clean content, got {result.returncode}. stderr: {result.stderr}"
        )

    def test_orchestrator_role_still_enforces_rule_10(self) -> None:
        """Content rule 10 (em-dash) MUST fire even when role=orchestrator.
        The role bypass only affects the final block-or-allow gate; content
        rules run first and BLOCK regardless of role."""
        content = "## Changes Manifest\n| `src/foo—bar.py` | fix |\n"
        payload = {
            "tool_name": "Write",
            "tool_input": {
                "file_path": "backlog/E1-F1-S1-T2.md",
                "content": content,
            },
        }
        result = _run_hook(payload, extra_env={"DEVBENCH_AGENT_ROLE": "orchestrator"})
        assert result.returncode == 2, (
            f"Expected exit 2 (rule 10 fires) even for orchestrator-role, "
            f"got {result.returncode}. stderr: {result.stderr}"
        )
        assert "rule 10" in result.stderr

    def test_orchestrator_role_still_enforces_rule_11(self, tmp_path: Path) -> None:
        """Content rule 11 (checkout_directory prefix) MUST fire even when role=orchestrator."""
        yaml_content = "repos:\n  org/examplepm:\n    checkout_directory: examplepm\n"
        config_dir = tmp_path / "backlog" / "config"
        config_dir.mkdir(parents=True)
        (config_dir / "devbench.yaml").write_text(yaml_content)

        content = "## Changes Manifest\n| `examplepm/src/foo.py` | add feature |\n"
        payload = {
            "tool_name": "Write",
            "tool_input": {
                "file_path": "backlog/E1-F1-S1-T3.md",
                "content": content,
            },
        }
        result = _run_hook(
            payload,
            extra_env={
                "DEVBENCH_AGENT_ROLE": "orchestrator",
                "DEVBENCH_WORKSPACE_ROOT": str(tmp_path),
            },
        )
        assert result.returncode == 2, (
            f"Expected exit 2 (rule 11 fires) even for orchestrator-role, "
            f"got {result.returncode}. stderr: {result.stderr}"
        )
        assert "rule 11" in result.stderr

    def test_executor_role_still_blocks(self) -> None:
        """BLOCK: executor role on a backlog/**/*.md write is rejected with exit 2."""
        content = "## Changes Manifest\n| `src/foo.py` | add feature |\n"
        payload = {
            "tool_name": "Write",
            "tool_input": {
                "file_path": "backlog/E1-F1-S1-T4.md",
                "content": content,
            },
        }
        result = _run_hook(payload, extra_env={"DEVBENCH_AGENT_ROLE": "executor"})
        assert result.returncode == 2
        assert "guard-work-unit-write" in result.stderr

    def test_missing_role_defaults_to_block(self) -> None:
        """BLOCK: missing DEVBENCH_AGENT_ROLE defaults to executor-tier behaviour
        (preserves the original safety guarantee for legacy callers)."""
        content = "## Changes Manifest\n| `src/foo.py` | add feature |\n"
        payload = {
            "tool_name": "Write",
            "tool_input": {
                "file_path": "backlog/E1-F1-S1-T5.md",
                "content": content,
            },
        }
        # Also strip legacy DEVBENCH_WORKSPACE_ROOT and DEVBENCH_LOG_FILE per AC-197-9.
        _stripped = {"DEVBENCH_WORKSPACE_ROOT", "DEVBENCH_LOG_FILE", "DEVBENCH_AGENT_ROLE"}
        env = {k: v for k, v in os.environ.items() if k not in _stripped}
        result = subprocess.run(
            ["bash", str(SCRIPT_PATH)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
        )
        assert result.returncode == 2
        assert "guard-work-unit-write" in result.stderr

    def test_unknown_role_defaults_to_block(self) -> None:
        """BLOCK: an unrecognised DEVBENCH_AGENT_ROLE value defaults to BLOCK."""
        content = "## Changes Manifest\n| `src/foo.py` | add feature |\n"
        payload = {
            "tool_name": "Write",
            "tool_input": {
                "file_path": "backlog/E1-F1-S1-T6.md",
                "content": content,
            },
        }
        result = _run_hook(payload, extra_env={"DEVBENCH_AGENT_ROLE": "rogue-agent-007"})
        assert result.returncode == 2
        assert "guard-work-unit-write" in result.stderr


@pytest.mark.unit
class TestGuardWorkUnitWriteWorkspaceAnchoring:
    """With DEVBENCH_WORKSPACE_ROOT naming a workspace, for an absolute path only its backlog/ tree is work-unit space.

    A target repository checked out inside the workspace is not work-unit space, even when a
    directory on its path is named ``backlog`` (including the workspace root itself).
    """

    @pytest.fixture(params=["ws", "backlog"])
    def workspace(self, request: pytest.FixtureRequest, tmp_path: Path) -> Path:
        """A synthetic workspace; one variant has a root directory literally named backlog."""
        root = tmp_path / request.param
        (root / "backlog" / "config").mkdir(parents=True)
        (root / "checkout" / "docs").mkdir(parents=True)
        return root

    @staticmethod
    def _run(root: Path | str | None, path: str, **extra: str) -> subprocess.CompletedProcess:
        """Run the hook; a root of None leaves DEVBENCH_WORKSPACE_ROOT unset."""
        env = {"DEVBENCH_AGENT_ROLE": "", "DEVBENCH_ALLOW_BACKLOG_EDIT": ""}
        if root is not None:
            env["DEVBENCH_WORKSPACE_ROOT"] = str(root)
        env.update(extra)
        return _run_hook(_make_write_payload(path), extra_env=env)

    @pytest.mark.parametrize(
        "relative",
        [
            "checkout/docs/guide.md",
            "checkout/README.md",
            "checkout/backlog/notes.md",
            "checkout/BACKLOG.md",
            "checkout/docs/nested/deeper/page.md",
        ],
    )
    def test_repo_markdown_outside_the_backlog_tree_is_allowed(self, workspace: Path, relative: str) -> None:
        result = self._run(workspace, str(workspace / relative))
        assert result.returncode == 0, result.stderr

    @pytest.mark.parametrize(
        "relative",
        [
            "backlog/E1/E1-F1/E1-F1-S1/E1-F1-S1-T1.md",
            "backlog/E1.md",
            "backlog/nested/deep/path/unit.md",
        ],
    )
    def test_work_unit_files_in_the_workspace_backlog_tree_are_blocked(self, workspace: Path, relative: str) -> None:
        result = self._run(workspace, str(workspace / relative))
        assert result.returncode == 2
        assert "guard-work-unit-write" in result.stderr

    @pytest.mark.parametrize("relative", ["BACKLOG.md", "backlog/BACKLOG.md", "backlog/E1/BACKLOG.md"])
    def test_workspace_backlog_index_is_blocked(self, workspace: Path, relative: str) -> None:
        result = self._run(workspace, str(workspace / relative))
        assert result.returncode == 2
        assert "guard-backlog" in result.stderr

    def test_workspace_backlog_index_override_still_works(self, workspace: Path) -> None:
        result = self._run(workspace, str(workspace / "BACKLOG.md"), DEVBENCH_ALLOW_BACKLOG_EDIT="1")
        assert result.returncode == 0

    def test_config_files_in_the_workspace_are_allowed(self, workspace: Path) -> None:
        result = self._run(workspace, str(workspace / "backlog" / "config" / "AGENT-INSTRUCTIONS.md"))
        assert result.returncode == 0

    @pytest.mark.parametrize(
        "spelling", ["{ws}/backlog/notes.json", "backlog/notes.json"], ids=["absolute", "relative"]
    )
    def test_only_markdown_files_under_the_backlog_tree_are_work_units(self, workspace: Path, spelling: str) -> None:
        result = self._run(workspace, spelling.format(ws=workspace))
        assert result.returncode == 0, result.stderr

    def test_trailing_slash_on_the_root_is_ignored(self, workspace: Path) -> None:
        root = f"{workspace}/"
        assert self._run(root, str(workspace / "checkout" / "docs" / "guide.md")).returncode == 0
        assert self._run(root, str(workspace / "backlog" / "E1.md")).returncode == 2

    def test_workspace_reached_through_a_symlink_is_still_recognised(self, workspace: Path) -> None:
        link = workspace.parent / "link-to-workspace"
        link.symlink_to(workspace, target_is_directory=True)
        assert self._run(link, str(workspace / "backlog" / "E1.md")).returncode == 2
        assert self._run(link, str(workspace / "checkout" / "docs" / "guide.md")).returncode == 0

    def test_orchestrator_role_may_edit_anchored_work_unit_files(self, workspace: Path) -> None:
        result = self._run(workspace, str(workspace / "backlog" / "E1.md"), DEVBENCH_AGENT_ROLE="orchestrator")
        assert result.returncode == 0

    def test_content_rules_still_apply_to_anchored_work_unit_files(self, workspace: Path) -> None:
        payload = {
            "tool_name": "Write",
            "tool_input": {"file_path": str(workspace / "backlog" / "E1.md"), "content": f"a{chr(0x2014)}b\n"},
        }
        env = {"DEVBENCH_WORKSPACE_ROOT": str(workspace), "DEVBENCH_AGENT_ROLE": "orchestrator"}
        result = _run_hook(payload, extra_env=env)
        assert result.returncode == 2
        assert "rule 10" in result.stderr

    def test_without_a_workspace_root_any_backlog_component_still_matches(self, tmp_path: Path) -> None:
        """Fallback: with no workspace known, the legacy path-component match is unchanged."""
        env = {"DEVBENCH_AGENT_ROLE": ""}
        result = _run_hook(_make_write_payload(str(tmp_path / "backlog" / "checkout" / "docs" / "guide.md")), env)
        assert result.returncode == 2
        assert "guard-work-unit-write" in result.stderr

    @pytest.mark.parametrize("root", [None, "", "/"], ids=["unset", "empty", "filesystem-root"])
    @pytest.mark.parametrize(
        ("relative", "code", "marker"),
        [
            ("backlog/checkout/docs/guide.md", 2, "guard-work-unit-write"),
            ("backlog/../checkout/docs/guide.md", 2, "guard-work-unit-write"),
            ("checkout/BACKLOG.md", 2, "guard-backlog"),
            ("checkout/backlog/config/AGENT-INSTRUCTIONS.md", 0, ""),
            ("checkout/docs/guide.md", 0, ""),
        ],
    )
    def test_an_unset_empty_or_filesystem_root_keeps_the_legacy_match(
        self, tmp_path: Path, root: str | None, relative: str, code: int, marker: str
    ) -> None:
        result = self._run(root, f"{tmp_path}/{relative}")
        assert result.returncode == code, result.stderr
        assert marker in result.stderr

    @pytest.mark.parametrize("root", ["//", "///", "////"], ids=["two-slashes", "three-slashes", "four-slashes"])
    def test_a_root_made_only_of_slashes_keeps_the_legacy_match(self, tmp_path: Path, root: str) -> None:
        result = self._run(root, f"{tmp_path}/backlog/checkout/docs/guide.md")
        assert result.returncode == 2
        assert "guard-work-unit-write" in result.stderr

    @pytest.mark.parametrize(
        ("spelling", "marker"),
        [
            ("{ws}/checkout/../backlog/E1.md", "guard-work-unit-write"),
            ("{ws}//backlog/E1.md", "guard-work-unit-write"),
            ("{ws}/./backlog/E1.md", "guard-work-unit-write"),
            ("/{ws}/backlog/E1.md", "guard-work-unit-write"),
            ("./backlog/E1.md", "guard-work-unit-write"),
            ("{ws}/backlog/config/../E1.md", "guard-work-unit-write"),
            ("{ws}/checkout/../BACKLOG.md", "guard-backlog"),
        ],
        ids=["dotdot", "double-slash", "dot", "leading-double-slash", "relative-dot", "config-dotdot", "index-dotdot"],
    )
    def test_a_spelling_that_lands_in_the_workspace_backlog_tree_is_still_blocked(
        self, workspace: Path, spelling: str, marker: str
    ) -> None:
        result = self._run(workspace, spelling.format(ws=workspace))
        assert result.returncode == 2
        assert marker in result.stderr

    @pytest.mark.parametrize(
        "spelling",
        ["{ws}/backlog/../checkout/docs/guide.md", "{ws}/checkout/../backlog/config/AGENT-INSTRUCTIONS.md"],
        ids=["leaves-the-tree", "config-file"],
    )
    def test_a_spelling_is_judged_by_where_it_lands(self, workspace: Path, spelling: str) -> None:
        result = self._run(workspace, spelling.format(ws=workspace))
        assert result.returncode == 0, result.stderr

    @pytest.mark.parametrize("suffix", ["", "/", "//"])
    def test_a_root_that_cannot_be_resolved_keeps_only_its_logical_form(self, tmp_path: Path, suffix: str) -> None:
        root = tmp_path / "absent"
        blocked = self._run(f"{root}{suffix}", str(root / "backlog" / "E1.md"))
        index = self._run(f"{root}{suffix}", str(root / "BACKLOG.md"))
        allowed = self._run(f"{root}{suffix}", str(root / "checkout" / "docs" / "guide.md"))
        assert (blocked.returncode, index.returncode, allowed.returncode) == (2, 2, 0), allowed.stderr
        assert "guard-backlog" in index.stderr

    def test_a_symlinked_root_is_recognised_for_a_path_spelled_through_the_link(self, workspace: Path) -> None:
        link = workspace.parent / "link-to-workspace"
        link.symlink_to(workspace, target_is_directory=True)
        assert self._run(link, str(link / "backlog" / "E1.md")).returncode == 2
        assert self._run(link, str(link / "checkout" / "docs" / "guide.md")).returncode == 0

    def test_the_characters_of_the_root_are_literal(self, tmp_path: Path) -> None:
        root = tmp_path / "ws [a]"
        (root / "backlog").mkdir(parents=True)
        assert self._run(root, str(root / "backlog" / "E1.md")).returncode == 2
        assert self._run(root, str(tmp_path / "ws a" / "backlog" / "E1.md")).returncode == 0

    @pytest.mark.parametrize(
        ("path", "code", "marker"),
        [
            ("backlog/E1.md", 2, "guard-work-unit-write"),
            ("BACKLOG.md", 2, "guard-backlog"),
            ("backlog/config/AGENT-INSTRUCTIONS.md", 0, ""),
        ],
    )
    def test_a_relative_path_is_judged_by_its_own_prefix_whatever_the_root(
        self, workspace: Path, path: str, code: int, marker: str
    ) -> None:
        result = self._run(workspace, path)
        assert result.returncode == code, result.stderr
        assert marker in result.stderr

    def test_rule_11_still_applies_to_an_anchored_work_unit_write(self, workspace: Path) -> None:
        (workspace / "backlog" / "config" / "devbench.yaml").write_text(
            "repos:\n  org/examplepm:\n    checkout_directory: examplepm\n"
        )
        payload = {
            "tool_name": "Write",
            "tool_input": {
                "file_path": str(workspace / "backlog" / "E1.md"),
                "content": "## Changes Manifest\n| `examplepm/src/foo.py` | add feature |\n",
            },
        }
        env = {"DEVBENCH_WORKSPACE_ROOT": str(workspace), "DEVBENCH_AGENT_ROLE": "orchestrator"}
        result = _run_hook(payload, extra_env=env)
        assert result.returncode == 2
        assert "rule 11" in result.stderr
        assert "blocked write to work unit file" not in result.stderr

    def test_the_messages_name_the_path_as_given(self, workspace: Path) -> None:
        spelling = f"{workspace}/checkout/../backlog/E1.md"
        blocked = self._run(workspace, spelling)
        assert blocked.returncode == 2
        assert f"blocked write to work unit file: {spelling}\n" in blocked.stderr
        index = f"{workspace}/checkout/../BACKLOG.md"
        allowed = self._run(workspace, index, DEVBENCH_ALLOW_BACKLOG_EDIT="1")
        assert allowed.returncode == 0
        assert f"ALLOWED via DEVBENCH_ALLOW_BACKLOG_EDIT=1: {index}\n" in allowed.stderr
        payload = {"tool_name": "Write", "tool_input": {"file_path": spelling, "content": f"a{chr(0x2014)}b\n"}}
        env = {"DEVBENCH_WORKSPACE_ROOT": str(workspace), "DEVBENCH_AGENT_ROLE": "orchestrator"}
        ruled = _run_hook(payload, extra_env=env)
        assert ruled.returncode == 2
        assert f"in proposed content for {spelling}\n" in ruled.stderr

    def test_the_backlog_edit_override_does_not_reach_a_work_unit(self, workspace: Path) -> None:
        result = self._run(workspace, str(workspace / "backlog" / "E1.md"), DEVBENCH_ALLOW_BACKLOG_EDIT="1")
        assert result.returncode == 2
        assert "guard-work-unit-write" in result.stderr

    def test_a_config_folder_nested_in_the_workspace_backlog_tree_is_not_the_config_folder(
        self, workspace: Path
    ) -> None:
        result = self._run(workspace, str(workspace / "backlog" / "nested" / "backlog" / "config" / "E1.md"))
        assert result.returncode == 2
        assert "guard-work-unit-write" in result.stderr


@pytest.mark.unit
class TestGuardWorkUnitWriteScriptShape:
    """The script stays parseable, is free of ten bash 4 constructs and states the scope it enforces in its header."""

    def test_the_script_parses(self) -> None:
        result = subprocess.run(["bash", "-n", str(SCRIPT_PATH)], capture_output=True, text=True, check=False)
        assert (result.returncode, result.stderr) == (0, "")

    @pytest.mark.parametrize("construct", BASH_4_CONSTRUCTS)
    def test_the_script_holds_no_construct_that_bash_3_2_lacks(self, construct: str) -> None:
        assert re.search(construct, SCRIPT_PATH.read_text(encoding="utf-8")) is None

    @pytest.mark.parametrize("fragment", HEADER_FRAGMENTS.values(), ids=HEADER_FRAGMENTS.keys())
    def test_the_header_states_the_scope_the_legacy_match_and_the_normalisation_limits(self, fragment: str) -> None:
        lines = SCRIPT_PATH.read_text(encoding="utf-8").splitlines()[1:]
        comment_lines = itertools.takewhile(lambda line: line.startswith("#"), lines)
        header = " ".join(line.removeprefix("#").strip() for line in comment_lines)
        assert fragment in header
