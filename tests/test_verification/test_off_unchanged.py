"""With the feature off or unconfigured, nothing a workspace sees changes.

Each golden in ``goldens/`` is a surface rendered at the commit before the feature (``surfaces.py``). A surface that
the feature does not touch must render exactly as its golden, the ``read-unit --strip-comments`` read included. The
command listings may differ by the new command's lines and by nothing else, and the help text of ``run-tests`` may grow
as long as its old text stays its head. The other visible changes with the feature off are pinned where they are
described: the marker refusal, ``config-resolve`` and the new command below; the arguments after the unit id of
``run-tests`` in ``test_run_tests_reader.py``; the guard in ``tests/unit/test_guard_verification_evidence.py``.

The check that ``git-ops`` and ``git-ops-finalize`` make before a commit adds no visible change with the feature off.
The calls of the two commit methods are goldens too (``git-ops-*.txt``): every ``git`` call and every command they
run, in order, with the repository they leave. They are rendered under each way of being off, which must give the same
text, and a child process, a lock, a record or a changed byte under the checkout or the workspace is a failure.
"""

from __future__ import annotations

import dataclasses
import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from test_verification import surfaces
from test_verification.conftest import (
    FIRST_UNIT,
    OFF_CONFIGURATIONS,
    CommitCheck,
    VerificationWorkspace,
    commit_check_config,
    markers,
    snapshot,
)

from devbench.config_loader import RuntimeConfig, VerificationConfig, load_runtime_config
from devbench.github import git_ops

FAST_COMMAND_WITH_A_SELECTION = "check-tool {selected}"
SELECTOR = "list-affected"
FAST_TIER_DECLARED: dict[str, Any] = {
    "fast": [FAST_COMMAND_WITH_A_SELECTION],
    "select": SELECTOR,
    "select_timeout": 5,
    "escalate_paths": ["pyproject.toml", "src/**"],
    "suite_wait_warning_share": 0.5,
    "canary_every_n_units": 1,
}
# The three ways verification is off, each with a fast tier, a selector, escalation paths, a share and a canary
# declared where the configuration can hold them, so that a selector that started, a path that was listed, a figure
# that was computed or a counter that was written would show.
OFF_WITH_FAST_TIER_DECLARED: dict[str, dict[str, Any]] = {
    "no-section": {"section": False},
    "disabled-with-tiers": {"enabled": False, **FAST_TIER_DECLARED},
    "disabled-for-the-repo": {**FAST_TIER_DECLARED, "repo_override": {"enabled": False}},
}
NEW_COMMANDS = ("run-verification", "verification-runs")
LISTING_GOLDENS = ("usage.txt", "help.txt")
UNKNOWN_COMMAND_GOLDEN = "unknown-command.txt"
AVAILABLE_PREFIX = "Available: "
CONFIG_GOLDENS = ("runtime-config.json", "sample-config.json")
HEAD_GOLDENS = ("help-run-tests.txt",)
EXACT_GOLDENS = tuple(
    name
    for name in surfaces.RENDERERS
    if name not in (*LISTING_GOLDENS, UNKNOWN_COMMAND_GOLDEN, *CONFIG_GOLDENS, *HEAD_GOLDENS)
)
NEW_CONFIG_FIELDS = ("verification", "agent_sandbox", "agent_docker")
NEW_NESTED_CONFIG_FIELDS = ("git_ops.push_after_commit", "git_ops.push_checkpoints")
COMMIT_GOLDENS = (
    "git-ops-commit-local-staged.txt",
    "git-ops-commit-local-clean.txt",
    "git-ops-commit-and-push-staged.txt",
    "git-ops-commit-and-push-finalize.txt",
    "git-ops-commit-and-push-origin-absent.txt",
    "git-ops-commit-and-push-origin-behind.txt",
    "git-ops-commit-and-push-origin-current.txt",
)
DEFERRED_GOLDEN = "git-ops-deferred.txt"
PLUGIN_ROOT = surfaces.tree_root() / "plugin" / "devbench-orchestrate"
PINNED_PROMPTS = (PLUGIN_ROOT / "agents", PLUGIN_ROOT / "skills" / "orchestrate" / "SKILL.md")
FEATURE_STRINGS = (
    "run-verification",
    "verification-runs",
    "verification-records",
    "VERIFICATION_RUN",
    "VERIFICATION_FALLBACK",
    "VERIFICATION_CANARY",
    "escalate_paths",
    "canary_every_n_units",
    "suite_wait_warning_share",
    "{selected}",
    "tier_requested",
)


def test_every_golden_file_has_a_renderer_and_the_reverse() -> None:
    on_disk = {path.name for path in surfaces.GOLDENS_DIR.iterdir()}
    assert on_disk == set(surfaces.RENDERERS)


@pytest.mark.parametrize("name", EXACT_GOLDENS)
def test_a_surface_renders_exactly_as_it_did_before_the_feature(name: str, golden: Callable[[str], str]) -> None:
    assert surfaces.RENDERERS[name]() == golden(name)


def test_the_calls_of_the_commit_methods_and_of_deferred_git_ops_are_exact_goldens() -> None:
    assert {*COMMIT_GOLDENS, DEFERRED_GOLDEN} == {name for name in surfaces.RENDERERS if name.startswith("git-ops-")}
    assert {*COMMIT_GOLDENS, DEFERRED_GOLDEN} <= set(EXACT_GOLDENS)


@pytest.mark.parametrize("configured", OFF_CONFIGURATIONS)
@pytest.mark.parametrize("name", COMMIT_GOLDENS)
def test_the_commit_methods_make_the_same_calls_in_every_way_of_being_off(
    name: str, configured: str, golden: Callable[[str], str]
) -> None:
    with mock.patch.object(
        git_ops, "RUNTIME_CONFIG", commit_check_config(commands=("false",), **OFF_CONFIGURATIONS[configured])
    ):
        assert surfaces.RENDERERS[name]() == golden(name)


def sections_of(rendering: str) -> tuple[str, str, str]:
    """The exit line, the standard output and the standard error of a ``CliResult.render`` text."""
    exit_line, _, rest = rendering.partition("\n--- stdout ---\n")
    stdout, _, stderr = rest.partition("\n--- stderr ---\n")
    return exit_line, stdout, stderr


@pytest.mark.parametrize("name", HEAD_GOLDENS)
def test_a_help_text_that_grew_keeps_the_old_text_as_its_head(name: str, golden: Callable[[str], str]) -> None:
    old_exit, old_stdout, old_stderr = sections_of(golden(name))
    exit_line, stdout, stderr = sections_of(surfaces.RENDERERS[name]())

    assert (exit_line, stderr) == (old_exit, old_stderr)
    assert stdout.startswith(old_stdout)


@pytest.mark.parametrize("name", LISTING_GOLDENS)
def test_the_command_listing_differs_only_by_the_new_command_lines(name: str, golden: Callable[[str], str]) -> None:
    before = set(golden(name).splitlines())
    now = set(surfaces.RENDERERS[name]().splitlines())
    assert before - now == set()
    assert all(line.startswith(tuple(f"  {command} " for command in NEW_COMMANDS)) for line in now - before)


def test_the_unknown_command_output_differs_only_by_the_new_command_names(golden: Callable[[str], str]) -> None:
    def split(text: str) -> tuple[list[str], set[str]]:
        lines = text.splitlines()
        (available,) = (line for line in lines if line.startswith(AVAILABLE_PREFIX))
        others = [line for line in lines if line != available]
        return others, set(available.removeprefix(AVAILABLE_PREFIX).split(", "))

    others_before, names_before = split(golden(UNKNOWN_COMMAND_GOLDEN))
    others_now, names_now = split(surfaces.RENDERERS[UNKNOWN_COMMAND_GOLDEN]())
    assert others_now == others_before
    assert names_before - names_now == set()
    assert names_now - names_before <= set(NEW_COMMANDS)


@pytest.mark.parametrize("command", NEW_COMMANDS)
def test_each_new_command_is_listed(command: str) -> None:
    listed = surfaces.RENDERERS["usage.txt"]().splitlines()

    assert [line for line in listed if line.startswith(f"  {command} ")] != []


@pytest.mark.parametrize(
    ("name", "render"),
    [
        ("runtime-config.json", surfaces.render_default_runtime_config),
        ("sample-config.json", surfaces.render_sample_runtime_config),
    ],
)
def test_the_config_snapshots_equal_the_baseline_apart_from_the_new_field(
    name: str, render: Callable[..., str], golden: Callable[[str], str]
) -> None:
    assert render(ignore=(*NEW_CONFIG_FIELDS, *NEW_NESTED_CONFIG_FIELDS)) == golden(name)


@dataclasses.dataclass
class _Nested:
    kept: int = 1
    dropped: int = 2


@dataclasses.dataclass
class _Small:
    nested: _Nested = dataclasses.field(default_factory=_Nested)
    top: int = 3


def test_a_dotted_name_removes_only_that_nested_key() -> None:
    rendered = json.loads(surfaces.render_config(_Small(), ignore=("nested.dropped",)))

    assert rendered == {"nested": {"kept": 1}, "top": 3}


def test_a_name_without_a_dot_removes_the_whole_top_level_field_as_before() -> None:
    rendered = json.loads(surfaces.render_config(_Small(), ignore=("nested",)))

    assert rendered == {"top": 3}


def test_a_name_that_is_absent_is_ignored_dotted_or_not() -> None:
    everything = json.loads(surfaces.render_config(_Small()))
    absent = ("missing", "nested.missing", "missing.deeper", "top.deeper")

    assert json.loads(surfaces.render_config(_Small(), ignore=absent)) == everything


def test_the_sample_config_leaves_verification_off() -> None:
    sample = load_runtime_config(surfaces.tree_root() / "sample-config.yaml", {})

    assert sample.verification == VerificationConfig() == RuntimeConfig().verification
    assert sample.verification.enabled is False


@pytest.mark.parametrize("configured", ["no-section", "disabled-with-tiers"])
def test_a_disabled_run_verification_spawns_nothing_and_creates_nothing(
    make_workspace: Callable[..., VerificationWorkspace],
    run_cli: Callable[..., surfaces.CliResult],
    tmp_path: Path,
    configured: str,
) -> None:
    prepared = make_workspace(section=configured == "disabled-with-tiers", enabled=False, fast=["true"])
    before = snapshot(tmp_path)

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("a child process was started")

    with (
        mock.patch("subprocess.Popen", refuse),
        mock.patch("devbench.cli.run_command", refuse),
        mock.patch("devbench.verification.state.run_command", refuse),
    ):
        result = run_cli(prepared, "run-verification", FIRST_UNIT, "--tier", "full")

    assert (result.exit_code, result.stdout) == (1, "")
    assert result.stderr == f"ERROR: verification is not enabled for {surfaces.REPO}\n"
    assert snapshot(tmp_path) == before
    assert not (prepared.workspace.root / ".devbench").exists()


@pytest.mark.parametrize("configured", OFF_WITH_FAST_TIER_DECLARED)
def test_with_the_feature_off_verification_runs_says_so_and_starts_reads_and_creates_nothing(
    make_workspace: Callable[..., VerificationWorkspace],
    run_cli: Callable[..., surfaces.CliResult],
    tmp_path: Path,
    configured: str,
) -> None:
    prepared = make_workspace(**OFF_WITH_FAST_TIER_DECLARED[configured])
    before = snapshot(tmp_path)

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("a child process was started or a store, an index or a unit was read")

    with (
        mock.patch("subprocess.Popen", refuse),
        mock.patch("devbench.cli.run_command", refuse),
        mock.patch("devbench.verification.state.run_command", refuse),
        mock.patch("devbench.cli.read_store", refuse),
        mock.patch("devbench.cli.read_unit_markers", refuse),
        mock.patch("devbench.cli.listing_lines", refuse),
        mock.patch("devbench.cli.BacklogParser", refuse),
        mock.patch("devbench.cli._resolve_work_unit_file", refuse),
        mock.patch("devbench.verification.store.RecordStore.keys", refuse),
        mock.patch("devbench.verification.store.RecordStore.read_all", refuse),
    ):
        result = run_cli(prepared, "verification-runs")

    assert (result.exit_code, result.stdout) == (1, "")
    assert result.stderr == "ERROR: verification is not enabled for any repository\n"
    assert snapshot(tmp_path) == before
    assert not (prepared.workspace.root / ".devbench").exists()


@pytest.mark.parametrize("configured", OFF_WITH_FAST_TIER_DECLARED)
def test_a_disabled_fast_run_verification_with_a_selector_declared_spawns_nothing_and_reads_nothing(
    make_workspace: Callable[..., VerificationWorkspace],
    run_cli: Callable[..., surfaces.CliResult],
    tmp_path: Path,
    configured: str,
) -> None:
    prepared = make_workspace(**OFF_WITH_FAST_TIER_DECLARED[configured])
    before = snapshot(tmp_path)

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("a child process was started, a path was listed or a unit was read")

    with (
        mock.patch("subprocess.Popen", refuse),
        mock.patch("devbench.cli.run_command", refuse),
        mock.patch("devbench.verification.state.run_command", refuse),
        mock.patch("devbench.cli._resolve_work_unit_file", refuse),
        mock.patch("devbench.cli._policy_inputs", refuse),
        mock.patch("devbench.cli.resolve_fast_request", refuse),
        mock.patch("devbench.verification.request.run_selector", refuse),
        mock.patch("devbench.verification.request.changed_paths", refuse),
    ):
        result = run_cli(prepared, "run-verification", FIRST_UNIT, "--tier", "fast")

    assert (result.exit_code, result.stdout) == (1, "")
    assert result.stderr == f"ERROR: verification is not enabled for {surfaces.REPO}\n"
    assert snapshot(tmp_path) == before
    assert not (prepared.workspace.root / ".devbench").exists()


@pytest.mark.parametrize("configured", OFF_WITH_FAST_TIER_DECLARED)
def test_with_the_feature_off_plain_read_unit_is_the_golden_and_starts_and_creates_nothing(
    make_workspace: Callable[..., VerificationWorkspace],
    run_cli: Callable[..., surfaces.CliResult],
    golden: Callable[[str], str],
    tmp_path: Path,
    configured: str,
) -> None:
    prepared = make_workspace(**OFF_WITH_FAST_TIER_DECLARED[configured])
    before = snapshot(tmp_path)

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("a child process was started")

    with (
        mock.patch("subprocess.Popen", refuse),
        mock.patch("devbench.cli.run_command", refuse),
        mock.patch("devbench.verification.state.run_command", refuse),
    ):
        result = run_cli(prepared, "read-unit", FIRST_UNIT)

    assert result.render(replace={str(prepared.workspace.root): surfaces.WORKSPACE_PLACEHOLDER}) == golden(
        "read-unit.txt"
    )
    assert snapshot(tmp_path) == before
    assert not (prepared.workspace.root / ".devbench").exists()


def report_rendering(result: surfaces.CliResult, prepared: VerificationWorkspace) -> str:
    """What ``report`` printed, in the form of its golden."""
    return surfaces.without_window_start(
        result.render(replace={str(prepared.workspace.root): surfaces.WORKSPACE_PLACEHOLDER})
    )


@pytest.mark.parametrize("configured", OFF_WITH_FAST_TIER_DECLARED)
def test_with_the_feature_off_report_once_is_the_golden_and_creates_no_record(
    make_workspace: Callable[..., VerificationWorkspace],
    run_report: Callable[..., surfaces.CliResult],
    golden: Callable[[str], str],
    configured: str,
) -> None:
    prepared = make_workspace(**OFF_WITH_FAST_TIER_DECLARED[configured])

    result = run_report(prepared, "report", "--once")

    assert report_rendering(result, prepared) == golden("report-once.txt")
    assert not prepared.records.exists()


@pytest.mark.parametrize("configured", OFF_WITH_FAST_TIER_DECLARED)
def test_with_the_feature_off_the_stored_snapshot_text_is_the_golden_and_creates_no_record(
    make_workspace: Callable[..., VerificationWorkspace],
    run_report: Callable[..., surfaces.CliResult],
    golden: Callable[[str], str],
    configured: str,
) -> None:
    prepared = make_workspace(**OFF_WITH_FAST_TIER_DECLARED[configured])

    result = run_report(prepared, "write-snapshot")

    assert (result.exit_code, result.stdout) == (0, "")
    assert surfaces.stored_snapshot_text(prepared.workspace) == golden("report-snapshot.txt")
    assert not prepared.records.exists()


@pytest.mark.parametrize("surface", ["report", "snapshot"])
def test_with_the_feature_off_a_record_and_a_marker_on_disk_leave_the_report_and_the_snapshot_as_they_were(
    make_workspace: Callable[..., VerificationWorkspace],
    run_cli: Callable[..., surfaces.CliResult],
    run_report: Callable[..., surfaces.CliResult],
    golden: Callable[[str], str],
    surface: str,
) -> None:
    prepared = make_workspace(full=["true"])
    assert run_cli(prepared, "run-verification", FIRST_UNIT, "--tier", "full").exit_code == 0
    assert len(prepared.key_directories()) == 1
    assert len(markers(prepared)) == 1
    config = prepared.workspace.config_file
    config.write_text(
        config.read_text(encoding="utf-8").replace('"enabled": true', '"enabled": false'), encoding="utf-8"
    )

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("a record, a store or a figure was read")

    with (
        mock.patch("devbench.reporting.report.read_store", refuse),
        mock.patch("devbench.reporting.report.report_figures", refuse),
        mock.patch("devbench.verification.stats.read_store", refuse),
        mock.patch("devbench.verification.stats.read_unit_markers", refuse),
        mock.patch("devbench.verification.store.RecordStore.keys", refuse),
        mock.patch("devbench.verification.store.RecordStore.read_all", refuse),
    ):
        if surface == "report":
            result = run_report(prepared, "report", "--once")
            assert report_rendering(result, prepared) == golden("report-once.txt")
        else:
            assert run_report(prepared, "write-snapshot").exit_code == 0
            assert surfaces.stored_snapshot_text(prepared.workspace) == golden("report-snapshot.txt")


@pytest.mark.parametrize("configured", OFF_CONFIGURATIONS)
def test_with_the_feature_off_the_check_before_a_commit_spawns_nothing_and_creates_nothing(
    tmp_repo_dir: Path, tmp_path: Path, configured: str
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = commit_check_config(commands=("false",), **OFF_CONFIGURATIONS[configured])
    before = snapshot(tmp_path)

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("a child process was started")

    with (
        mock.patch.object(git_ops, "RUNTIME_CONFIG", config),
        mock.patch.object(git_ops, "WORKSPACE_ROOT", workspace),
        mock.patch("subprocess.Popen", refuse),
        mock.patch("devbench.verification.state.run_command", refuse),
        mock.patch("devbench.verification.service.run_commands", refuse),
        mock.patch("devbench.verification.commit_check.raise_on_termination", refuse),
    ):
        git_ops.GitOpsService()._require_verified_tree(surfaces.REPO, tmp_repo_dir)

    assert snapshot(tmp_path) == before
    assert not (workspace / ".devbench").exists()


def test_with_both_new_keys_absent_the_check_before_a_commit_makes_no_counter_file_and_takes_no_turn(
    make_check: Callable[..., CommitCheck],
) -> None:
    check = make_check(commands=("true",))
    check.record_as_another_consumer()
    before = check.store().keys()

    with mock.patch("devbench.verification.commit_check.take_turn", side_effect=AssertionError("a turn was taken")):
        check.call()

    assert [path.name for path in check.key_directories()] == before
    assert check.store().keys() == before


@pytest.mark.parametrize("configured", ["no-section", "disabled-with-tiers"])
def test_with_the_feature_off_the_marker_tag_is_refused_beside_the_old_sentence(
    make_workspace: Callable[..., VerificationWorkspace],
    run_cli: Callable[..., surfaces.CliResult],
    configured: str,
) -> None:
    prepared = make_workspace(section=configured == "disabled-with-tiers", enabled=False, fast=["true"])
    before = prepared.comments

    result = run_cli(prepared, "log-comment", "executor", FIRST_UNIT, "see [VERIFICATION_RUN] for the result")

    assert result.exit_code == 1
    assert result.stdout == ""
    assert (
        "contains a bracketed phase tag (e.g. '[RED_OBSERVED]'); agent-supplied text cannot embed TDD phase markers."
        in result.stderr
    )
    assert result.stderr.endswith(" The verification marker '[VERIFICATION_RUN]' is rejected the same way.\n")
    assert prepared.comments == before


@pytest.mark.parametrize("configured", ["no-section", "disabled-with-tiers"])
def test_with_the_feature_off_config_resolve_lists_and_accepts_the_new_field(
    make_workspace: Callable[..., VerificationWorkspace],
    run_cli: Callable[..., surfaces.CliResult],
    golden: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
    configured: str,
) -> None:
    prepared = make_workspace(section=configured == "disabled-with-tiers", enabled=False, fast=["true"])
    workspace = prepared.workspace
    monkeypatch.setattr("devbench.config.RUNTIME_CONFIG", load_runtime_config(workspace.config_file, workspace.env))
    valid = ", ".join(sorted([*json.loads(golden("runtime-config.json")), *NEW_CONFIG_FIELDS]))

    listed = run_cli(prepared, "config-resolve", "")
    unknown = run_cli(prepared, "config-resolve", "no_such_field")
    resolved = run_cli(prepared, "config-resolve", *NEW_CONFIG_FIELDS)

    assert (listed.exit_code, listed.stdout) == (1, "")
    assert listed.stderr == f"ERROR: config-resolve requires at least one field name. Valid fields: {valid}\n"
    assert (unknown.exit_code, unknown.stdout) == (1, "")
    assert unknown.stderr == f"ERROR: unknown config field(s): no_such_field. Valid fields: {valid}\n"
    assert resolved.exit_code == 0
    assert json.loads(resolved.stdout)["verification"]["enabled"] is False


def prompts_mentioning_the_feature(paths: tuple[Path, ...]) -> list[str]:
    """``<file>: <string>`` for every feature string that a prompt file (or a file under a prompt directory) holds."""
    files = [file for path in paths for file in ([path] if path.is_file() else sorted(path.rglob("*.md")))]
    return [
        f"{file.name}: {text}" for file in files for text in FEATURE_STRINGS if text in file.read_text(encoding="utf-8")
    ]


def test_the_agent_prompts_and_the_orchestrate_skill_do_not_mention_the_feature() -> None:
    assert all(path.exists() for path in PINNED_PROMPTS)

    assert prompts_mentioning_the_feature(PINNED_PROMPTS) == []


@pytest.mark.parametrize("text", FEATURE_STRINGS)
def test_the_pin_finds_each_feature_string_in_a_copy_of_the_prompts(text: str, tmp_path: Path) -> None:
    agents = tmp_path / "agents"
    shutil.copytree(PINNED_PROMPTS[0], agents)
    skill = tmp_path / "SKILL.md"
    shutil.copyfile(PINNED_PROMPTS[1], skill)
    assert prompts_mentioning_the_feature((agents, skill)) == []

    with (agents / "review_team" / "test-reviewer.md").open("a", encoding="utf-8") as handle:
        handle.write(f"\nRun {text} first.\n")

    assert prompts_mentioning_the_feature((agents, skill)) == [f"test-reviewer.md: {text}"]
    with skill.open("a", encoding="utf-8") as handle:
        handle.write(f"\nRun {text} first.\n")
    assert prompts_mentioning_the_feature((agents, skill)) == [f"test-reviewer.md: {text}", f"SKILL.md: {text}"]
