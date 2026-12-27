"""Integration tests for Makefile target behaviours.

Covers:
- AC-FUNC-001: start-interactive adds --dangerously-skip-permissions by default
- AC-FUNC-002: DEVBENCH_SAFE_PERMISSIONS=1 suppresses --dangerously-skip-permissions
- AC-FUNC-003: help output includes env-var token for start-interactive
- AC-FUNC-004: help output includes env-var tokens for report-session and watch-live
- AC-FUNC-005: make -n start resolves unchanged (uv run python -m devbench.cli start)
- AC-CYCLE-001: end-to-end invocation via subprocess asserting observed CLI behaviour
- install wires the guard-hook runtime deps (jq + PyYAML for the system python3)
  through scripts/install-hook-deps.sh so a fresh checkout gets them from
  `make install`, not from tribal knowledge
- the sharded test gate (#33): worker flags, one coverage file per target, shards, the combine step and the
  concurrent `make validate`
"""

from __future__ import annotations

import itertools
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import pytest
import suite_support

# Repo root is two levels above this test file:
# tests/test_integration/test_make_targets.py -> tests/test_integration -> tests -> repo root
_REPO_ROOT = Path(__file__).parent.parent.parent


def _make_dry_run_result(
    target: str, env: dict[str, str] | None = None, *variables: str
) -> subprocess.CompletedProcess[str]:
    """Run ``make -n <target> <variables>``.

    The environment is the process environment without the state of the make and the pytest run that started
    this one, so a gate variable such as ``SHARD`` given to the outer run never changes what the dry run prints.
    ``env`` adds to it on purpose.
    """
    call_env = {**suite_support.make_env(os.environ), **(env or {})}
    return subprocess.run(
        ["make", "-n", target, *variables],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        env=call_env,
    )


def _make_dry_run(target: str, env: dict[str, str] | None = None, *variables: str) -> str:
    """Run ``make -n <target> <variables>`` and return combined stdout and stderr."""
    result = _make_dry_run_result(target, env, *variables)
    return result.stdout + result.stderr


def _make_help() -> str:
    """Run ``make help`` and return stdout."""
    result = subprocess.run(
        ["make", "help"],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        env=suite_support.make_env(os.environ),
    )
    return result.stdout


@pytest.mark.functional
class TestStartInteractiveFlag:
    """AC-FUNC-001 / AC-FUNC-002 / AC-CYCLE-001."""

    def test_default_includes_dangerously_skip_permissions(self) -> None:
        """AC-FUNC-001: make -n start-interactive includes --dangerously-skip-permissions by default."""
        env = {k: v for k, v in os.environ.items() if k != "DEVBENCH_SAFE_PERMISSIONS"}
        output = _make_dry_run("start-interactive", env=env)
        assert "--dangerously-skip-permissions" in output, (
            f"Expected '--dangerously-skip-permissions' in make -n start-interactive output, got:\n{output}"
        )

    def test_safe_permissions_one_omits_flag(self) -> None:
        """AC-FUNC-002: DEVBENCH_SAFE_PERMISSIONS=1 suppresses --dangerously-skip-permissions."""
        output = _make_dry_run("start-interactive", env={"DEVBENCH_SAFE_PERMISSIONS": "1"})
        assert "--dangerously-skip-permissions" not in output, (
            f"Expected '--dangerously-skip-permissions' to be absent when DEVBENCH_SAFE_PERMISSIONS=1, got:\n{output}"
        )

    def test_safe_permissions_zero_includes_flag(self) -> None:
        """AC-FUNC-001 variant: DEVBENCH_SAFE_PERMISSIONS=0 still includes the flag."""
        output = _make_dry_run("start-interactive", env={"DEVBENCH_SAFE_PERMISSIONS": "0"})
        assert "--dangerously-skip-permissions" in output, (
            f"Expected '--dangerously-skip-permissions' when DEVBENCH_SAFE_PERMISSIONS=0, got:\n{output}"
        )


@pytest.mark.functional
class TestStartUnchanged:
    """AC-FUNC-005 + auto-restart loop guards."""

    def test_start_resolves_to_cli_start(self) -> None:
        """AC-FUNC-005: make -n start invokes 'uv run python -m devbench.cli start'."""
        output = _make_dry_run("start")
        assert "uv run python -m devbench.cli start" in output, (
            f"Expected 'uv run python -m devbench.cli start' in make -n start output, got:\n{output}"
        )
        assert "--dangerously-skip-permissions" not in output, (
            f"Expected no '--dangerously-skip-permissions' in 'make -n start', got:\n{output}"
        )

    def test_start_recipe_includes_bounded_auto_restart_loop(self) -> None:
        """The start target must wrap cli.start in a while-loop bounded by
        DEVBENCH_MAX_AUTO_RESTARTS (default 3); only exit code 42 triggers
        a restart, anything else exits with the orchestrator's own rc. Any
        regression that drops the loop (or makes it unbounded) would
        re-introduce the bug where a RUNTIME_DEGRADATION-only NO_ACTIONABLE
        exit silently stops the run."""
        output = _make_dry_run("start")
        assert "DEVBENCH_MAX_AUTO_RESTARTS" in output, (
            f"Expected DEVBENCH_MAX_AUTO_RESTARTS in make -n start output, got:\n{output}"
        )
        assert "-ne 42" in output, f"Expected exit-code-42 conditional in make -n start output, got:\n{output}"
        assert "while" in output, f"Expected restart while-loop in make -n start output, got:\n{output}"
        assert "auto-restart" in output, f"Expected 'auto-restart' INFO message in make -n start output, got:\n{output}"
        assert "restart cap" in output, f"Expected 'restart cap' ERROR message in make -n start output, got:\n{output}"

    def test_start_recipe_loop_aborts_on_cap(self, tmp_path: Path) -> None:
        """Integration: stub `python -m devbench.cli start` to exit 42 every
        time. With DEVBENCH_MAX_AUTO_RESTARTS=2, the Makefile loop must run
        the command exactly 2 times, print the cap-exhausted error, and
        the recipe exits non-zero. GNU make returns 2 on any recipe failure
        regardless of the recipe's specific exit code, so we assert rc != 0
        + the cap-exhausted message on stderr to pin the actual behaviour
        rather than make's wrapping."""
        # Build a fake shim repo with a Makefile copy + stub python wrapper.
        shim_repo = tmp_path / "shim_repo"
        shim_repo.mkdir()
        # Copy real Makefile so we exercise the actual recipe text.
        real_makefile = (_REPO_ROOT / "Makefile").read_text(encoding="utf-8")
        (shim_repo / "Makefile").write_text(real_makefile, encoding="utf-8")
        # Stub `uv` that increments a counter and always exits 42.
        counter = shim_repo / "calls.txt"
        stub_uv = shim_repo / "uv"
        stub_uv.write_text(
            f'#!/usr/bin/env bash\necho "call" >> "{counter}"\nexit 42\n',
            encoding="utf-8",
        )
        stub_uv.chmod(0o755)
        env = {**os.environ, "PATH": f"{shim_repo}:{os.environ['PATH']}", "DEVBENCH_MAX_AUTO_RESTARTS": "2"}
        result = subprocess.run(
            ["make", "start"],
            cwd=shim_repo,
            capture_output=True,
            text=True,
            env=env,
        )
        assert result.returncode != 0, (
            f"Expected non-zero rc (cap exhausted), got 0.\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        call_count = counter.read_text(encoding="utf-8").count("call") if counter.exists() else 0
        assert call_count == 2, (
            f"Expected 2 attempts (cap=2), got {call_count}.\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert "restart cap" in result.stderr, f"Expected 'restart cap' error message on stderr, got:\n{result.stderr}"

    def test_start_recipe_loop_succeeds_after_one_restart(self, tmp_path: Path) -> None:
        """Integration: stub exits 42 once then 0 the next call. The loop
        should run exactly 2 times and exit with the wrapped command's
        final rc=0."""
        shim_repo = tmp_path / "shim_repo"
        shim_repo.mkdir()
        real_makefile = (_REPO_ROOT / "Makefile").read_text(encoding="utf-8")
        (shim_repo / "Makefile").write_text(real_makefile, encoding="utf-8")
        counter = shim_repo / "calls.txt"
        stub_uv = shim_repo / "uv"
        stub_uv.write_text(
            "#!/usr/bin/env bash\n"
            f'echo "call" >> "{counter}"\n'
            f'n=$(wc -l < "{counter}" | tr -d " ")\n'
            'if [ "$n" -lt 2 ]; then exit 42; fi\n'
            "exit 0\n",
            encoding="utf-8",
        )
        stub_uv.chmod(0o755)
        env = {**os.environ, "PATH": f"{shim_repo}:{os.environ['PATH']}", "DEVBENCH_MAX_AUTO_RESTARTS": "5"}
        result = subprocess.run(
            ["make", "start"],
            cwd=shim_repo,
            capture_output=True,
            text=True,
            env=env,
        )
        assert result.returncode == 0, (
            f"Expected rc=0 after one restart succeeded, got {result.returncode}.\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        call_count = counter.read_text(encoding="utf-8").count("call")
        assert call_count == 2, (
            f"Expected 2 attempts (one 42 + one 0), got {call_count}.\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )

    def test_start_recipe_does_not_restart_on_non_42_exit_code(self, tmp_path: Path) -> None:
        """Integration: stub exits with rc=7 (any non-42 failure). The loop
        must NOT restart -- the recipe is invoked exactly once. GNU make
        wraps the failure as rc=2 regardless of the original code; we
        pin the no-restart behaviour via the call count."""
        shim_repo = tmp_path / "shim_repo"
        shim_repo.mkdir()
        real_makefile = (_REPO_ROOT / "Makefile").read_text(encoding="utf-8")
        (shim_repo / "Makefile").write_text(real_makefile, encoding="utf-8")
        counter = shim_repo / "calls.txt"
        stub_uv = shim_repo / "uv"
        stub_uv.write_text(
            f'#!/usr/bin/env bash\necho "call" >> "{counter}"\nexit 7\n',
            encoding="utf-8",
        )
        stub_uv.chmod(0o755)
        env = {**os.environ, "PATH": f"{shim_repo}:{os.environ['PATH']}", "DEVBENCH_MAX_AUTO_RESTARTS": "5"}
        result = subprocess.run(
            ["make", "start"],
            cwd=shim_repo,
            capture_output=True,
            text=True,
            env=env,
        )
        assert result.returncode != 0, (
            f"Expected non-zero rc on stub failure, got 0.\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        call_count = counter.read_text(encoding="utf-8").count("call")
        assert call_count == 1, f"Expected exactly 1 attempt (no restart on non-42), got {call_count}"
        assert "auto-restart" not in result.stderr, f"Loop must NOT restart on non-42 exit. stderr:\n{result.stderr}"


@pytest.mark.functional
class TestHelpEnvVarTokens:
    """AC-FUNC-003 / AC-FUNC-004."""

    def test_help_start_interactive_lists_env_vars(self) -> None:
        """AC-FUNC-003: help shows env-var token for start-interactive."""
        output = _make_help()
        assert "start-interactive" in output, f"Expected 'start-interactive' in help output:\n{output}"
        assert "DEVBENCH_WORKSPACE_ROOT" in output, (
            f"Expected 'DEVBENCH_WORKSPACE_ROOT' in help output for start-interactive:\n{output}"
        )
        assert "DEVBENCH_CLAUDE_MODEL" in output, (
            f"Expected 'DEVBENCH_CLAUDE_MODEL' in help output for start-interactive:\n{output}"
        )
        assert "DEVBENCH_SAFE_PERMISSIONS" in output, (
            f"Expected 'DEVBENCH_SAFE_PERMISSIONS' in help output for start-interactive:\n{output}"
        )

    def test_help_report_session_lists_since(self) -> None:
        """AC-FUNC-004a: help shows [SINCE] token for report-session."""
        output = _make_help()
        assert "report-session" in output, f"Expected 'report-session' in help output:\n{output}"
        assert "SINCE" in output, f"Expected 'SINCE' in help output for report-session:\n{output}"

    def test_help_watch_live_lists_interval(self) -> None:
        """AC-FUNC-004b: help shows [INTERVAL] token for watch-live."""
        output = _make_help()
        assert "watch-live" in output, f"Expected 'watch-live' in help output:\n{output}"
        assert "INTERVAL" in output, f"Expected 'INTERVAL' in help output for watch-live:\n{output}"

    def test_help_start_interactive_line_format(self) -> None:
        """AC-FUNC-003 exact format: start-interactive line ends with env-var bracket token."""
        output = _make_help()
        lines = output.splitlines()
        start_interactive_lines = [ln for ln in lines if "start-interactive" in ln]
        assert start_interactive_lines, f"No 'start-interactive' line found in help output:\n{output}"
        # At least one line must contain the full env-var token
        token = "[DEVBENCH_WORKSPACE_ROOT, DEVBENCH_CLAUDE_MODEL, DEVBENCH_SAFE_PERMISSIONS]"
        matching = [ln for ln in start_interactive_lines if token in ln]
        assert matching, f"Expected a line containing '{token}' but start-interactive lines were:\n" + "\n".join(
            start_interactive_lines
        )

    def test_help_report_session_line_format(self) -> None:
        """AC-FUNC-004a exact format: report-session line ends with [SINCE]."""
        output = _make_help()
        lines = output.splitlines()
        report_session_lines = [ln for ln in lines if "report-session" in ln]
        assert report_session_lines, f"No 'report-session' line in help output:\n{output}"
        matching = [ln for ln in report_session_lines if "[SINCE]" in ln]
        assert matching, "Expected a line with '[SINCE]' but report-session lines were:\n" + "\n".join(
            report_session_lines
        )

    def test_help_watch_live_line_format(self) -> None:
        """AC-FUNC-004b exact format: watch-live line ends with [INTERVAL]."""
        output = _make_help()
        lines = output.splitlines()
        watch_live_lines = [ln for ln in lines if "watch-live" in ln]
        assert watch_live_lines, f"No 'watch-live' line in help output:\n{output}"
        matching = [ln for ln in watch_live_lines if "[INTERVAL]" in ln]
        assert matching, "Expected a line with '[INTERVAL]' but watch-live lines were:\n" + "\n".join(watch_live_lines)


@pytest.mark.functional
class TestCoverageGate:
    """The single consolidated ``test-coverage`` target enforces the package
    coverage floor.  Replaces the prior ``test-coverage-new`` per-module gate
    so there is exactly one coverage command surfaced to operators and CI.
    """

    def test_test_coverage_runs_against_devbench_package(self) -> None:
        output = _make_dry_run("test-coverage")
        assert "--cov=devbench" in output, f"Expected '--cov=devbench' in make -n test-coverage output, got:\n{output}"

    def test_test_coverage_enforces_98_percent_floor(self) -> None:
        output = _make_dry_run("test-coverage")
        assert "--cov-fail-under=98" in output, (
            f"Expected '--cov-fail-under=98' in make -n test-coverage output, got:\n{output}"
        )


@pytest.mark.functional
class TestInstallProvisionsHookDeps:
    """`make install` must provision the guard hooks' runtime deps (jq, PyYAML
    for the system python3 that guard-work-unit-write.sh resolves) via
    scripts/install-hook-deps.sh, in addition to `uv sync`. Without this a
    fresh macOS / minimal-Linux operator gets a Rule 11 guard that cannot
    run."""

    def test_install_runs_uv_sync_then_hook_deps(self) -> None:
        output = _make_dry_run("install")
        assert "uv sync --all-extras" in output, output
        assert "install-hook-deps" in output, output

    def test_install_hook_deps_target_invokes_script(self) -> None:
        output = _make_dry_run("install-hook-deps")
        assert "scripts/install-hook-deps.sh" in output, output

    def test_install_hook_deps_script_exists_executable_and_parses(self) -> None:
        script = _REPO_ROOT / "scripts" / "install-hook-deps.sh"
        assert script.exists(), f"missing {script}"
        assert os.access(script, os.X_OK), f"not executable: {script}"
        result = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr

    def test_help_lists_install_hook_deps(self) -> None:
        assert "install-hook-deps" in _make_help()


# ---------------------------------------------------------------------------
# The sharded test gate (#33): worker flags, shards, coverage files and a concurrent `make validate`
# ---------------------------------------------------------------------------

GATE_TARGETS = ("test-unit", "test-coverage", "test-release-tools")
SHARDED_TARGETS = ("test-unit", "test-coverage")


def _flat(output: str) -> str:
    """A dry run with its backslash continuations joined and its whitespace squeezed to single spaces."""
    return " ".join(output.replace("\\\n", " ").split())


@pytest.mark.functional
class TestWorkerFlags:
    """``TEST_WORKERS``, ``TEST_WORKERS_MAX`` and friends decide the pytest flags of every test target."""

    @pytest.mark.parametrize("target", GATE_TARGETS)
    def test_the_default_is_every_available_cpu_capped_at_eighteen(self, target: str) -> None:
        assert "-n auto --dist worksteal --maxprocesses 18" in _flat(_make_dry_run(target))

    @pytest.mark.parametrize("target", GATE_TARGETS)
    def test_a_number_is_exact_and_never_capped(self, target: str) -> None:
        output = _flat(_make_dry_run(target, None, "TEST_WORKERS=3"))

        assert "-n 3 --dist worksteal" in output
        assert "--maxprocesses" not in output

    @pytest.mark.parametrize("target", GATE_TARGETS)
    def test_a_number_ignores_the_cap(self, target: str) -> None:
        output = _flat(_make_dry_run(target, None, "TEST_WORKERS=3", "TEST_WORKERS_MAX=2"))

        assert "-n 3 --dist worksteal" in output
        assert "--maxprocesses" not in output

    @pytest.mark.parametrize("target", GATE_TARGETS)
    def test_zero_is_serial(self, target: str) -> None:
        output = _flat(_make_dry_run(target, None, "TEST_WORKERS=0"))

        assert "-n 0 --dist worksteal" in output
        assert "--maxprocesses" not in output

    @pytest.mark.parametrize("target", GATE_TARGETS)
    def test_an_empty_cap_lifts_it_so_every_available_cpu_is_used(self, target: str) -> None:
        output = _flat(_make_dry_run(target, None, "TEST_WORKERS_MAX="))

        assert "-n auto --dist worksteal" in output
        assert "--maxprocesses" not in output

    @pytest.mark.parametrize("target", GATE_TARGETS)
    def test_another_cap_replaces_the_default_one(self, target: str) -> None:
        assert "-n auto --dist worksteal --maxprocesses 6" in _flat(_make_dry_run(target, None, "TEST_WORKERS_MAX=6"))

    @pytest.mark.parametrize("target", GATE_TARGETS)
    def test_every_test_target_passes_the_time_budget(self, target: str) -> None:
        assert "--time-budget 300" in _flat(_make_dry_run(target))
        assert "--time-budget 45" in _flat(_make_dry_run(target, None, "TEST_BUDGET_SECONDS=45"))

    @pytest.mark.parametrize("target", GATE_TARGETS)
    def test_pytest_args_reach_every_test_target(self, target: str) -> None:
        assert "--shuffle-seed 11" in _flat(_make_dry_run(target, None, "PYTEST_ARGS=--shuffle-seed 11"))

    @pytest.mark.parametrize("target", GATE_TARGETS)
    def test_every_test_target_runs_a_locked_uv(self, target: str) -> None:
        assert "uv run --locked pytest" in _flat(_make_dry_run(target))

    def test_test_unit_keeps_its_report_flags(self) -> None:
        assert "uv run --locked pytest tests/ -v --tb=short -q" in _flat(_make_dry_run("test-unit"))

    def test_the_outer_runs_gate_variables_never_leak_into_a_dry_run(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name, value in {"SHARD": "2/4", "TEST_WORKERS": "5", "PYTEST_ARGS": "--leaked"}.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setenv("MAKEFLAGS", "SHARD=2/4")

        output = _flat(_make_dry_run("test-coverage"))

        assert "--shard" not in output
        assert "-n auto" in output
        assert "--leaked" not in output
        assert "--cov-fail-under=98" in output


@pytest.mark.functional
class TestShardVariable:
    @pytest.mark.parametrize("target", SHARDED_TARGETS)
    def test_it_is_passed_as_the_shard_flag(self, target: str) -> None:
        assert "--shard 2/4" in _flat(_make_dry_run(target, None, "SHARD=2/4"))

    @pytest.mark.parametrize("target", GATE_TARGETS)
    def test_without_it_there_is_no_shard_flag(self, target: str) -> None:
        assert "--shard" not in _flat(_make_dry_run(target))

    def test_the_release_tools_target_ignores_it(self) -> None:
        assert "--shard" not in _flat(_make_dry_run("test-release-tools", None, "SHARD=2/4"))

    @pytest.mark.parametrize("target", ["validate", "pre-push-check"])
    def test_the_gate_targets_stop_at_parse_time_when_given_a_shard_on_the_command_line(self, target: str) -> None:
        result = _make_dry_run_result(target, None, "SHARD=1/4")

        assert result.returncode == 2
        assert "SHARD" in result.stderr
        assert "Stop." in result.stderr
        assert result.stdout == ""

    @pytest.mark.parametrize("target", ["validate", "pre-push-check", "test-unit", "test-coverage"])
    def test_a_shard_that_is_only_exported_is_ignored_by_every_target(self, target: str) -> None:
        result = _make_dry_run_result(target, {"SHARD": "1/4"})

        assert result.returncode == 0, result.stderr
        assert "--shard" not in _flat(result.stdout)

    def test_a_shard_that_is_only_exported_leaves_the_coverage_floor_and_the_main_file_in_place(
        self, tmp_path: Path
    ) -> None:
        result, calls = _shim_make(tmp_path, "test-coverage", environment={"SHARD": "1/4"})

        assert result.returncode == 0, result.stdout + result.stderr
        (call,) = calls
        assert call.coverage_file == ".coverage.main"
        assert "--cov-fail-under=98" in call.arguments
        assert "--shard" not in call.arguments

    @pytest.mark.parametrize(("target", "shard"), [("test-unit", "2/4"), ("test-coverage", "1/4")])
    def test_a_shard_on_the_command_line_still_reaches_the_target_that_shards(self, target: str, shard: str) -> None:
        assert f"--shard {shard}" in _flat(_make_dry_run(target, None, f"SHARD={shard}"))

    def test_a_sharded_coverage_run_drops_the_floor_and_the_report(self) -> None:
        tokens = _flat(_make_dry_run("test-coverage", None, "SHARD=2/4")).split()

        assert "--cov=devbench" in tokens
        assert "--cov-report=" in tokens
        assert not [token for token in tokens if token.startswith("--cov-fail-under")]
        assert "--cov-report=term-missing" not in tokens

    def test_the_default_coverage_run_keeps_the_floor_the_precision_and_the_report(self) -> None:
        tokens = _flat(_make_dry_run("test-coverage")).split()

        assert {"--cov=devbench", "--cov-report=term-missing", "--cov-fail-under=98", "--cov-precision=2"} <= set(
            tokens
        )
        assert "--cov-report=" not in tokens


# A uv that runs nothing: it records what it was asked to run, with the environment a recipe gave it. It appends one
# line when it starts and one when it ends and, in between, waits until SHIM_PEERS calls have started (at most 300
# rounds of 0.1 s), so calls that make runs together are alive together by construction. Nothing here reads a clock,
# and it uses only printf, grep -c, sleep with a fraction, $$ and shell arithmetic, so it runs on macOS and Linux.
_RECORDING_UV = """\
#!/usr/bin/env bash
name=$(basename "$0")
if [ "$name" = uv ]; then
  if [ "$1" = run ]; then shift; fi
  if [ "$1" = --locked ]; then shift; fi
fi
tool=$name
if [ "$name" = uv ]; then tool=$1; fi
id=$$
printf '%s start %s %s|%s\\n' "$id" "$tool" "${COVERAGE_FILE-unset}" "$*" >> "$SHIM_LOG"
sleep "${SHIM_SLEEP:-0}"
waited=0
while [ "$(grep -c '^[0-9]* start ' "$SHIM_LOG")" -lt "${SHIM_PEERS:-1}" ] && [ "$waited" -lt 300 ]; do
  sleep 0.1
  waited=$((waited + 1))
done
printf '%s end\\n' "$id" >> "$SHIM_LOG"
if [ "$tool" = "${SHIM_FAIL:-}" ]; then exit 3; fi
"""


@dataclass(frozen=True)
class RecordedCall:
    """One call of the shim; ``start`` and ``end`` are the positions of its two lines in the log."""

    tool: str
    coverage_file: str
    arguments: str
    start: int
    end: int


def _make_project(tmp_path: Path) -> Path:
    """A ``project`` folder holding a copy of the real Makefile and an empty ``shims`` folder for a fake ``uv``."""
    project = tmp_path / "project"
    (project / "shims").mkdir(parents=True)
    (project / "Makefile").write_text((_REPO_ROOT / "Makefile").read_text(encoding="utf-8"), encoding="utf-8")
    return project


def _write_shim(project: Path, name: str, text: str) -> None:
    shim = project / "shims" / name
    shim.write_text(text, encoding="utf-8")
    shim.chmod(0o755)


def _shim_env(project: Path, variables: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment of a make that finds the shims of ``project`` first; ``variables`` are added on purpose."""
    return {
        **suite_support.make_env(os.environ),
        "PATH": f"{project / 'shims'}:{os.environ['PATH']}",
        **(variables or {}),
    }


def _shim_make(
    tmp_path: Path,
    *arguments: str,
    sleep: str = "0",
    peers: int = 1,
    fail: str = "",
    environment: Mapping[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[RecordedCall]]:
    """Run ``make <arguments>`` on a copy of the real Makefile with a recording ``uv`` and ``uvx`` first on ``PATH``."""
    project = _make_project(tmp_path)
    for name in ("uv", "uvx"):
        _write_shim(project, name, _RECORDING_UV)
    log = tmp_path / "calls.log"
    variables = {
        "SHIM_LOG": str(log),
        "SHIM_SLEEP": sleep,
        "SHIM_PEERS": str(peers),
        "SHIM_FAIL": fail,
        **(environment or {}),
    }
    result = subprocess.run(
        ["make", *arguments],
        cwd=project,
        capture_output=True,
        text=True,
        env=_shim_env(project, variables),
        check=False,
    )
    return result, _recorded_calls(log)


def _recorded_calls(log: Path) -> list[RecordedCall]:
    if not log.exists():
        return []
    starts: dict[str, tuple[int, str, str, str]] = {}
    calls: list[RecordedCall] = []
    for position, line in enumerate(log.read_text(encoding="utf-8").splitlines()):
        head, _, arguments = line.partition("|")
        call_id, kind, *rest = head.split()
        if kind == "start":
            starts[call_id] = (position, rest[0], rest[1], arguments)
        else:
            start, tool, coverage_file, command = starts.pop(call_id)
            calls.append(RecordedCall(tool, coverage_file, command, start, position))
    return sorted(calls, key=lambda call: call.start)


def _overlap(first: RecordedCall, second: RecordedCall) -> bool:
    """Both calls started before either ended: the order of the lines of the log, never a clock."""
    return first.start < second.end and second.start < first.end


# What a recording shim must not use: the tools that GNU has and the BSD tools of macOS lack or read differently.
# Each is built from two fragments, so no file holds the tool it forbids.
GNU_ONLY_TOOLS = (
    "da" + "te",
    "%" + "N",
    "stat" + " -c",
    "sed" + " -i",
    "readlink" + " -f",
    "seq" + " -w",
    "time" + "out",
    "grep" + " -P",
)


@pytest.mark.functional
class TestTheShimAndThisFileUseNoGnuOnlyTool:
    @pytest.mark.parametrize("tool", GNU_ONLY_TOOLS)
    def test_the_recording_shim_does_not(self, tool: str) -> None:
        assert not re.search(rf"(?<![\w-]){re.escape(tool)}(?![\w-])", _RECORDING_UV)

    @pytest.mark.parametrize("tool", GNU_ONLY_TOOLS)
    def test_this_file_does_not_name_one_either(self, tool: str) -> None:
        source = Path(__file__).read_text(encoding="utf-8")

        assert not re.search(rf"(?<![\w-]){re.escape(tool)}(?![\w-])", source)


@pytest.mark.functional
class TestOneCoverageFilePerTarget:
    """Two targets that measure coverage at the same time must never write one file."""

    def _coverage_file(self, tmp_path: Path, *arguments: str) -> str:
        result, calls = _shim_make(tmp_path, *arguments)
        assert result.returncode == 0, result.stdout + result.stderr
        (call,) = calls
        return call.coverage_file

    def test_the_main_run_writes_the_main_file(self, tmp_path: Path) -> None:
        assert self._coverage_file(tmp_path, "test-coverage") == ".coverage.main"

    def test_the_release_tools_run_writes_its_own_file(self, tmp_path: Path) -> None:
        assert self._coverage_file(tmp_path, "test-release-tools") == ".coverage.tools"

    def test_a_shard_writes_a_file_named_for_the_shard(self, tmp_path: Path) -> None:
        assert self._coverage_file(tmp_path, "test-coverage", "SHARD=2/4") == ".coverage.shard.2of4"

    def test_the_run_without_coverage_writes_none(self, tmp_path: Path) -> None:
        assert self._coverage_file(tmp_path, "test-unit") == "unset"

    @pytest.mark.parametrize("target", GATE_TARGETS)
    def test_no_recipe_sets_the_file_inline(self, target: str) -> None:
        assert "COVERAGE_FILE=" not in _flat(_make_dry_run(target))

    def test_every_name_is_distinct(self, tmp_path: Path) -> None:
        names = {
            self._coverage_file(tmp_path / f"run{index}", *arguments)
            for index, arguments in enumerate(
                [
                    ("test-coverage",),
                    ("test-release-tools",),
                    ("test-coverage", "SHARD=1/2"),
                    ("test-coverage", "SHARD=2/2"),
                ]
            )
        }

        assert len(names) == 4

    @pytest.mark.parametrize("name", [".coverage.main", ".coverage.shard.2of4", ".coverage.tools"])
    def test_git_ignores_each_file(self, name: str) -> None:
        result = subprocess.run(["git", "check-ignore", "-q", name], cwd=_REPO_ROOT, check=False)

        assert result.returncode == 0, f".gitignore must ignore {name}"


# The calls ``make validate`` makes through uv and uvx, in no fixed order: the eight a recording shim sees.
VALIDATE_TOOL_CALLS = ["ruff", "bandit", "ruff", "mypy", "pytest", "uvx", "uvx", "pytest"]
# ``lint-workflows`` makes its two uvx calls one after the other, so one call fewer is alive at the same time: a
# barrier that waited for all eight would only end at its bound of 30 s.
VALIDATE_CALLS_ALIVE_TOGETHER = len(VALIDATE_TOOL_CALLS) - 1


@pytest.mark.functional
class TestValidateRunsItsPrerequisitesConcurrently:
    """``make validate`` starts a lint and a test target at once; no other goal and no exit code changes."""

    def test_a_lint_target_and_a_test_target_overlap_in_time(self, tmp_path: Path) -> None:
        result, calls = _shim_make(tmp_path, "validate", peers=VALIDATE_CALLS_ALIVE_TOGETHER)

        lint = next(call for call in calls if call.tool == "ruff")
        coverage = next(call for call in calls if call.tool == "pytest" and "--cov=devbench" in call.arguments)
        tools = next(call for call in calls if call.tool == "pytest" and "--cov=release_ops" in call.arguments)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _overlap(lint, coverage)
        assert _overlap(coverage, tools)

    def test_every_prerequisite_still_runs_exactly_once(self, tmp_path: Path) -> None:
        result, calls = _shim_make(tmp_path, "validate")

        assert result.returncode == 0, result.stdout + result.stderr
        assert sorted(call.tool for call in calls) == sorted(VALIDATE_TOOL_CALLS)

    def test_the_closing_echo_is_printed_once_after_a_green_run(self, tmp_path: Path) -> None:
        result, _ = _shim_make(tmp_path, "validate")

        assert result.stdout.count("All validations passed") == 1

    def test_validate_jobs_of_one_is_the_serial_escape(self, tmp_path: Path) -> None:
        # The pause is only there so that a switch that did nothing would show as overlapping calls: a run that
        # really is serial cannot overlap, however long the pause is.
        result, calls = _shim_make(tmp_path, "validate", "VALIDATE_JOBS=1", sleep="0.2")

        assert result.returncode == 0, result.stdout + result.stderr
        assert not [pair for pair in itertools.pairwise(calls) if _overlap(*pair)]

    def test_a_failing_prerequisite_fails_validate_and_skips_the_closing_echo(self, tmp_path: Path) -> None:
        result, _ = _shim_make(tmp_path, "validate", fail="mypy")

        assert result.returncode != 0
        assert "All validations passed" not in result.stdout

    def test_pre_push_check_is_concurrent_too(self, tmp_path: Path) -> None:
        result, calls = _shim_make(tmp_path, "pre-push-check", peers=VALIDATE_CALLS_ALIVE_TOGETHER)

        lint = next(call for call in calls if call.tool == "ruff")
        coverage = next(call for call in calls if call.tool == "pytest" and "--cov=devbench" in call.arguments)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _overlap(lint, coverage)

    def test_a_goal_other_than_validate_stays_serial(self, tmp_path: Path) -> None:
        result, calls = _shim_make(tmp_path, "lint", sleep="0.2")

        assert result.returncode == 0, result.stdout + result.stderr
        assert [call.tool for call in calls] == ["ruff", "bandit"]
        assert not _overlap(calls[0], calls[1])


def _write_coverage_data(directory: Path, name: str, lines: list[int]) -> None:
    import coverage

    data = coverage.CoverageData(basename=str(directory / name))
    data.add_lines({str(directory / "module.py"): lines})
    data.write()


@pytest.mark.functional
class TestCoverageCombine:
    """``make test-coverage-combine`` merges the shard files and holds the 98 percent floor on the whole."""

    @pytest.fixture
    def project(self, tmp_path: Path) -> Path:
        project = _make_project(tmp_path)
        (project / "module.py").write_text("first = 1\nsecond = 2\n", encoding="utf-8")
        _write_shim(project, "uv", f'#!/usr/bin/env bash\nshift 2\nexec "{sys.executable}" -m "$@"\n')
        return project

    def _combine(self, project: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["make", "test-coverage-combine"],
            cwd=project,
            capture_output=True,
            text=True,
            env=_shim_env(project),
            check=False,
        )

    def test_the_shards_together_cover_what_no_shard_covers_alone(self, project: Path) -> None:
        _write_coverage_data(project, ".coverage.shard.1of2", [1])
        _write_coverage_data(project, ".coverage.shard.2of2", [2])

        result = self._combine(project)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "100.00%" in result.stdout
        assert (project / ".coverage.main").exists()

    def test_a_combined_total_under_the_floor_fails(self, project: Path) -> None:
        _write_coverage_data(project, ".coverage.shard.1of2", [1])
        _write_coverage_data(project, ".coverage.shard.2of2", [1])

        result = self._combine(project)

        assert result.returncode != 0
        assert "50.00%" in result.stdout

    def test_no_shard_file_fails_the_target(self, project: Path) -> None:
        result = self._combine(project)

        assert result.returncode != 0
        assert "non-existent path" in result.stdout + result.stderr


@pytest.mark.functional
@pytest.mark.parametrize("target", GATE_TARGETS)
def test_the_dry_run_of_every_gate_target_expands_every_variable(target: str) -> None:
    assert "$(" not in _make_dry_run(target)
