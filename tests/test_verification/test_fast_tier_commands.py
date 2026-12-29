"""``run-verification --tier fast`` and ``run-tests --tier fast`` as a caller runs them: the block, the marker, the log.

Most cases run the command in this process (``run_cli``) against a workspace whose checkout is a real git repository.
Four start a real ``devbench`` process, because the argv, the output, the exit code and the orchestrator log file are
the point: a selected fast run, a failing selector whose warning must reach the log file, an escalation and
``run-tests --tier fast``. Each runs through ``Workspace.run``, which waits for the process for at most 120 seconds, and
the commands, selectors and scripts they run end at once by themselves, so none can hang.
"""

from __future__ import annotations

import logging
import shlex
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from test_verification import surfaces
from test_verification.conftest import (
    FIRST_UNIT,
    VerificationWorkspace,
    block_of,
    count_to,
    executions,
    markers,
    sh,
    tail_of,
)
from test_verification.surfaces import CliResult

from devbench import cli
from devbench.verification import service
from devbench.verification.service import VerificationOutcome
from devbench.verification.store import RecordStore

Prepared = Callable[..., VerificationWorkspace]
RunCli = Callable[..., CliResult]
FAST = ("run-verification", FIRST_UNIT, "--tier", "fast")
LINES = ("tests/test_one.py", "tests/test_two.py")
UNDECLARED = f"ERROR: verification tier 'fast' is not declared for {surfaces.REPO}\n"


@pytest.fixture(autouse=True)
def keep_the_log_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let ``caplog`` see the log of a command run in this process: ``main`` would replace the root handlers."""
    monkeypatch.setattr(cli, "setup_logging", lambda: None)


def selector(counter: Path, *lines: str, exit_code: int = 0) -> str:
    printed = "".join(f"echo {shlex.quote(line)}; " for line in lines)
    return sh(f"cat > /dev/null; echo run >> {counter}; {printed}exit {exit_code}")


def fast_command(record: Path) -> str:
    """A fast command that takes the selection and notes in ``record`` the arguments it was run with."""
    return f"sh -c 'echo run \"$@\" >> {record}' sh {{selected}}"


def declare_unit(prepared: VerificationWorkspace, *, task_type: str | None, manifest_file: str) -> None:
    """Give the unit a ``## Task Type`` (when ``task_type`` is set) and one Manifest row, ``manifest_file``."""
    unit_file = prepared.workspace.unit_file
    text = unit_file.read_text(encoding="utf-8").replace("| `src/app.py` | add |", f"| `{manifest_file}` | add |")
    if task_type is not None:
        text = text.replace("## Target Repository", f"## Task Type: {task_type}\n\n## Target Repository")
    unit_file.write_text(text, encoding="utf-8")


def records_of(prepared: VerificationWorkspace) -> list[Any]:
    store = RecordStore(prepared.records)
    return [stored.record for directory in prepared.key_directories() for stored in store.read_all(directory.name)]


def fallbacks_logged(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and "VERIFICATION_FALLBACK" in record.getMessage()
    ]


def test_a_selected_fast_run_says_which_tier_it_asked_for_which_ran_and_why(
    make_workspace: Prepared, run_cli: RunCli, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ran, counter = tmp_path / "fast.log", tmp_path / "selector.count"
    prepared = make_workspace(fast=[fast_command(ran)], select=selector(counter, *LINES))
    (prepared.repo / "src.txt").write_text("changed\n", encoding="utf-8")

    with caplog.at_level(logging.DEBUG):
        result = run_cli(prepared, *FAST)

    block = block_of(result)
    assert (result.exit_code, result.stderr) == (0, "")
    assert result.stdout.splitlines()[:4] == [
        "verification: pass",
        "tier: fast",
        "tier_requested: fast",
        "reason: selected",
    ]
    assert "fallback" not in block
    assert (block["cached"], ran.read_text(encoding="utf-8")) == ("false", f"run {LINES[0]} {LINES[1]}\n")
    (found,) = markers(prepared)
    assert (found["tier"], found["result"], found["key"]) == ("fast", "pass", block["key"])
    (record,) = records_of(prepared)
    assert record.tier == "fast"
    assert shlex.split(record.commands[0])[-2:] == list(LINES)
    assert fallbacks_logged(caplog) == []


def test_a_fast_command_computes_the_state_twice_when_it_runs_and_once_when_a_record_answers(
    make_workspace: Prepared, run_cli: RunCli, tmp_path: Path
) -> None:
    prepared = make_workspace(fast=[fast_command(tmp_path / "fast.log")], select=selector(tmp_path / "n", *LINES))

    with mock.patch.object(service, "compute_code_state", wraps=service.compute_code_state) as states:
        first = run_cli(prepared, *FAST)
        ran_calls = states.call_count
        states.reset_mock()
        second = run_cli(prepared, *FAST)

    assert (block_of(first)["cached"], ran_calls) == ("false", 2)
    assert (block_of(second)["cached"], states.call_count) == ("true", 1)


def test_a_failing_selector_runs_the_full_tier_says_so_and_logs_the_fallback_once(
    make_workspace: Prepared, run_cli: RunCli, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    counter = tmp_path / "full.count"
    prepared = make_workspace(
        full=[count_to(counter)],
        fast=[fast_command(tmp_path / "fast.log")],
        select=selector(tmp_path / "n", exit_code=3),
    )

    with caplog.at_level(logging.WARNING):
        result = run_cli(prepared, *FAST)

    block = block_of(result)
    assert result.exit_code == 0
    assert result.stdout.splitlines()[:5] == [
        "verification: pass",
        "tier: full",
        "tier_requested: fast",
        "reason: selector_failed",
        "fallback: selector_failed",
    ]
    assert executions(counter) == 1
    assert not (tmp_path / "fast.log").exists()
    (record,) = records_of(prepared)
    assert (record.tier, record.result) == ("full", "pass")
    assert [marker["tier"] for marker in markers(prepared)] == ["full"]
    assert fallbacks_logged(caplog) == [
        f"[VERIFICATION_FALLBACK] unit={FIRST_UNIT} repo={surfaces.REPO} reason=selector_failed"
    ]
    again = run_cli(prepared, "run-tests", FIRST_UNIT)
    assert (block_of(again)["key"], block_of(again)["cached"], executions(counter)) == (block["key"], "true", 1)


def test_the_full_record_that_a_fallback_made_is_the_one_a_plain_run_tests_serves_and_a_fail_is_refetched_as_full(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = make_workspace(full=["false"], fast=["true {selected}"])

    first = run_cli(prepared, *FAST)
    second = run_cli(prepared, *FAST)
    plain = run_cli(prepared, "run-tests", FIRST_UNIT)

    assert (first.exit_code, second.exit_code, plain.exit_code) == (1, 1, 1)
    assert block_of(first)["cached"] == "false"
    assert block_of(second)["cached"] == block_of(plain)["cached"] == "true"
    assert block_of(second)["key"] == block_of(plain)["key"] == block_of(first)["key"]
    assert block_of(second)["hint"] == f"run-verification {FIRST_UNIT} --tier full --no-cache runs it again"
    assert "tier_requested" not in block_of(plain)
    assert len(records_of(prepared)) == 1


def test_after_a_fast_pass_a_plain_run_tests_runs_the_full_tier_once_and_leaves_the_fast_record_alone(
    make_workspace: Prepared, run_cli: RunCli, tmp_path: Path
) -> None:
    counter = tmp_path / "full.count"
    prepared = make_workspace(full=[count_to(counter)], fast=["true"])

    fast = run_cli(prepared, *FAST)
    (fast_record,) = records_of(prepared)
    assert (block_of(fast)["tier"], executions(counter)) == ("fast", 0)
    plain = run_cli(prepared, "run-tests", FIRST_UNIT)
    again = run_cli(prepared, "run-tests", FIRST_UNIT)

    assert executions(counter) == 1
    assert (block_of(plain)["tier"], block_of(plain)["cached"]) == ("full", "false")
    assert (block_of(again)["cached"], block_of(again)["key"]) == ("true", block_of(plain)["key"])
    assert block_of(plain)["key"] != block_of(fast)["key"]
    assert fast_record in records_of(prepared)
    assert sorted(record.tier for record in records_of(prepared)) == ["fast", "full"]


def test_a_changed_path_that_matches_an_escalation_glob_runs_the_full_tier_and_is_not_a_fallback(
    make_workspace: Prepared, run_cli: RunCli, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    selector_count = tmp_path / "selector.count"
    prepared = make_workspace(
        fast=["true {selected}"], select=selector(selector_count, *LINES), escalate_paths=["src/**"]
    )
    (prepared.repo / "src").mkdir()
    (prepared.repo / "src" / "module.py").write_text("changed\n", encoding="utf-8")

    with caplog.at_level(logging.DEBUG):
        result = run_cli(prepared, *FAST)

    assert result.exit_code == 0
    assert result.stdout.splitlines()[:4] == [
        "verification: pass",
        "tier: full",
        "tier_requested: fast",
        "reason: escalation",
    ]
    assert "fallback" not in block_of(result)
    assert executions(selector_count) == 0
    assert fallbacks_logged(caplog) == []
    assert [record.tier for record in records_of(prepared)] == ["full"]


def test_a_docs_unit_with_no_production_row_runs_only_the_commands_that_take_no_selection(
    make_workspace: Prepared, run_cli: RunCli, tmp_path: Path
) -> None:
    counter = tmp_path / "selector.count"
    prepared = make_workspace(fast=["true", "true {selected}"], select=selector(counter, *LINES))
    declare_unit(prepared, task_type="docs", manifest_file="docs/guide.md")

    result = run_cli(prepared, *FAST)

    assert result.exit_code == 0
    assert result.stdout.splitlines()[:4] == [
        "verification: pass",
        "tier: fast",
        "tier_requested: fast",
        "reason: unselected",
    ]
    assert executions(counter) == 0
    (record,) = records_of(prepared)
    assert record.commands == ["true"]


@pytest.mark.parametrize(
    ("task_type", "manifest_file", "reason"),
    [
        ("docs", "src/app.py", "selected"),
        ("chore", "src/app.py", "selected"),
        ("chore", "docs/guide.md", "unselected"),
        ("feature", "docs/guide.md", "selected"),
        ("test-only", "tests/test_app.py", "selected"),
        (None, "docs/guide.md", "selected"),
    ],
    ids=[
        "docs-with-a-production-row",
        "chore-with-a-production-row",
        "chore-without",
        "feature",
        "test-only",
        "no-type",
    ],
)
def test_the_unit_file_decides_the_policy_inputs(
    make_workspace: Prepared,
    run_cli: RunCli,
    tmp_path: Path,
    task_type: str | None,
    manifest_file: str,
    reason: str,
) -> None:
    prepared = make_workspace(fast=["true", "true {selected}"], select=selector(tmp_path / "n", *LINES))
    declare_unit(prepared, task_type=task_type, manifest_file=manifest_file)

    result = run_cli(prepared, *FAST)

    assert (result.exit_code, block_of(result)["reason"]) == (0, reason)


def test_a_manifest_that_cannot_be_parsed_counts_as_production_rows(
    make_workspace: Prepared, run_cli: RunCli, tmp_path: Path
) -> None:
    prepared = make_workspace(fast=["true", "true {selected}"], select=selector(tmp_path / "n", *LINES))
    declare_unit(prepared, task_type="docs", manifest_file="docs/guide.md")
    unit_file = prepared.workspace.unit_file
    unit_file.write_text(unit_file.read_text(encoding="utf-8").split("## Changes Manifest")[0], encoding="utf-8")

    result = run_cli(prepared, *FAST)

    assert (result.exit_code, block_of(result)["reason"]) == (0, "selected")


def test_a_unit_file_that_cannot_be_read_counts_as_production_rows(
    make_workspace: Prepared, run_cli: RunCli, tmp_path: Path
) -> None:
    prepared = make_workspace(fast=["true", "true {selected}"], select=selector(tmp_path / "n", *LINES))
    declare_unit(prepared, task_type="docs", manifest_file="docs/guide.md")
    gone = prepared.workspace.unit_file.parent / "gone.md"
    # The first call reads the unit for the policy; the second is the one that appends the marker, which needs the file.
    found = [gone, prepared.workspace.unit_file]

    with mock.patch.object(cli, "_resolve_work_unit_file", side_effect=found):
        result = run_cli(prepared, *FAST)

    assert (result.exit_code, block_of(result)["reason"]) == (0, "selected")


def test_run_tests_with_a_fast_tier_resolves_the_request_the_same_way_and_without_a_tier_it_is_the_full_tier(
    make_workspace: Prepared, run_cli: RunCli, tmp_path: Path
) -> None:
    prepared = make_workspace(fast=[fast_command(tmp_path / "fast.log")], select=selector(tmp_path / "n", *LINES))

    fast = run_cli(prepared, "run-tests", FIRST_UNIT, "--tier", "fast")
    full = run_cli(prepared, "run-tests", FIRST_UNIT)

    assert fast.stdout.splitlines()[:4] == [
        "verification: pass",
        "tier: fast",
        "tier_requested: fast",
        "reason: selected",
    ]
    assert full.stdout.splitlines()[:2] == ["verification: pass", "tier: full"]
    assert "tier_requested" not in block_of(full)
    assert "reason" not in block_of(full)
    assert block_of(fast)["key"] != block_of(full)["key"]


def test_a_full_request_resolves_nothing_and_reads_neither_the_unit_nor_a_selector(
    make_workspace: Prepared, run_cli: RunCli, tmp_path: Path
) -> None:
    counter = tmp_path / "selector.count"
    prepared = make_workspace(fast=["true {selected}"], select=selector(counter, *LINES), escalate_paths=["src/**"])
    refuse = AssertionError("the policy was read for a request for the full tier")

    with mock.patch.object(cli, "_policy_inputs", side_effect=refuse):
        for argv in (("run-verification", FIRST_UNIT, "--tier", "full"), ("run-tests", FIRST_UNIT)):
            result = run_cli(prepared, *argv)
            assert result.exit_code == 0
            assert "tier_requested" not in result.stdout

    assert executions(counter) == 0


def test_an_undeclared_fast_tier_is_refused_with_the_same_text_before_the_unit_is_read(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = make_workspace()
    refuse = AssertionError("the policy was read before the fast tier was found to be declared")

    with mock.patch.object(cli, "_policy_inputs", side_effect=refuse):
        for argv in (FAST, ("run-tests", FIRST_UNIT, "--tier", "fast")):
            result = run_cli(prepared, *argv)

            assert (result.exit_code, result.stdout, result.stderr) == (1, "", UNDECLARED)


@pytest.mark.parametrize(
    "argv", [(*FAST, "--bogus"), ("run-verification", FIRST_UNIT, "--tier", "medium")], ids=["bogus-flag", "bad-tier"]
)
def test_a_bad_argument_still_exits_2_before_anything_is_resolved(
    make_workspace: Prepared, run_cli: RunCli, argv: tuple[str, ...]
) -> None:
    prepared = make_workspace(fast=["true"])
    refuse = AssertionError("resolved")

    with mock.patch.object(cli, "_policy_inputs", side_effect=refuse):
        result = run_cli(prepared, *argv)

    assert result.exit_code == 2
    assert result.stdout == ""


def test_a_run_that_is_still_going_prints_the_fast_lines_too_and_exits_4(
    make_workspace: Prepared, run_cli: RunCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepared = make_workspace(fast=["true {selected}"])

    def still_running(request: Any, store: Any, **kwargs: Any) -> VerificationOutcome:
        return VerificationOutcome("a" * 64, None, cached=False, waited_seconds=0.0)

    monkeypatch.setattr(cli, "ensure_record", still_running)

    result = run_cli(prepared, *FAST)

    assert result.exit_code == 4
    assert result.stdout.splitlines()[:7] == [
        "verification: running",
        "tier: full",
        "tier_requested: fast",
        "reason: selector_not_declared",
        "fallback: selector_not_declared",
        "key: " + "a" * 12,
        "cached: false",
    ]
    assert tail_of(result) == []


def test_a_resolution_that_cannot_build_the_full_request_is_refused_as_any_refusal_is(
    make_workspace: Prepared, run_cli: RunCli
) -> None:
    prepared = make_workspace(fast=["true {selected}"])
    refusal = "verification tier 'full' is not declared for org/repo-a"
    real = cli._build_verification_request

    def refuse_the_full_tier(*args: Any, **kwargs: Any) -> Any:
        return refusal if kwargs.get("tier") == "full" else real(*args, **kwargs)

    with mock.patch.object(cli, "_build_verification_request", refuse_the_full_tier):
        result = run_cli(prepared, *FAST)

    assert (result.exit_code, result.stdout, result.stderr) == (1, "", f"ERROR: {refusal}\n")


def test_process_a_selected_fast_run(make_workspace: Prepared, tmp_path: Path) -> None:
    ran = tmp_path / "fast.log"
    prepared = make_workspace(fast=[fast_command(ran)], select=selector(tmp_path / "n", *LINES))
    (prepared.repo / "src.txt").write_text("changed\n", encoding="utf-8")

    result = prepared.workspace.run(*FAST)

    assert result.exit_code == 0
    assert result.stdout.splitlines()[:4] == [
        "verification: pass",
        "tier: fast",
        "tier_requested: fast",
        "reason: selected",
    ]
    assert ran.read_text(encoding="utf-8") == f"run {LINES[0]} {LINES[1]}\n"
    assert [marker["tier"] for marker in markers(prepared)] == ["fast"]


def test_process_a_failing_selector_reaches_the_orchestrator_log_file_and_the_block(
    make_workspace: Prepared, tmp_path: Path
) -> None:
    prepared = make_workspace(fast=["true {selected}"], select=selector(tmp_path / "n", exit_code=5))

    result = prepared.workspace.run(*FAST)

    log = (prepared.workspace.root / "logs" / "orchestrator.log").read_text(encoding="utf-8")
    line = f"[VERIFICATION_FALLBACK] unit={FIRST_UNIT} repo={surfaces.REPO} reason=selector_failed"
    assert result.exit_code == 0
    assert result.stdout.splitlines()[:5] == [
        "verification: pass",
        "tier: full",
        "tier_requested: fast",
        "reason: selector_failed",
        "fallback: selector_failed",
    ]
    assert log.count(line) == 1
    assert "WARNING" in next(row for row in log.splitlines() if line in row)
    assert [record.tier for record in records_of(prepared)] == ["full"]


def test_process_an_escalation_runs_the_full_tier_and_logs_no_fallback(
    make_workspace: Prepared, tmp_path: Path
) -> None:
    counter = tmp_path / "selector.count"
    prepared = make_workspace(fast=["true {selected}"], select=selector(counter, *LINES), escalate_paths=["*.toml"])
    (prepared.repo / "pyproject.toml").write_text("[tool]\n", encoding="utf-8")

    result = prepared.workspace.run(*FAST)

    log_file = prepared.workspace.root / "logs" / "orchestrator.log"
    assert result.exit_code == 0
    assert result.stdout.splitlines()[:4] == [
        "verification: pass",
        "tier: full",
        "tier_requested: fast",
        "reason: escalation",
    ]
    assert executions(counter) == 0
    assert "VERIFICATION_FALLBACK" not in (log_file.read_text(encoding="utf-8") if log_file.exists() else "")


def test_process_run_tests_with_a_fast_tier(make_workspace: Prepared, tmp_path: Path) -> None:
    ran = tmp_path / "fast.log"
    prepared = make_workspace(fast=[fast_command(ran)], select=selector(tmp_path / "n", *LINES))

    result = prepared.workspace.run("run-tests", FIRST_UNIT, "--tier", "fast")

    assert result.exit_code == 0
    assert result.stdout.splitlines()[:4] == [
        "verification: pass",
        "tier: fast",
        "tier_requested: fast",
        "reason: selected",
    ]
    assert ran.read_text(encoding="utf-8") == f"run {LINES[0]} {LINES[1]}\n"
