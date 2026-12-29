"""A request for the fast tier, resolved on real git and the real runner: what runs, under which key, and why.

Every request that cannot be decided as ``fast`` runs as the ``full`` tier: the full commands, under the full key, so
the commit check and every other caller share the record. The reason a request ran as it did is one of three that are
not failures (``selected``, ``unselected``, ``escalation``) or one of eight fallbacks, each logged once. The commands
under test are ``true``, ``sh -c`` scripts that count their runs, and selectors that are scripts too.
"""

from __future__ import annotations

import contextlib
import logging
import shlex
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from test_verification import surfaces
from test_verification.conftest import (
    FIRST_UNIT,
    SECOND_UNIT,
    CommitCheck,
    count_to,
    executions,
    sh,
    unmerge_a_path,
)

from devbench import constants
from devbench.config_loader import get_effective_verification
from devbench.verification import request as request_module
from devbench.verification import service
from devbench.verification.key import describe_selection
from devbench.verification.request import FastResolution, resolve_fast_request
from devbench.verification.selector import SelectionFallbackError
from devbench.verification.service import keyed_state
from devbench.verification.state import CodeStateError

MakeCheck = Callable[..., CommitCheck]
TAKES_SELECTION = "check-tool {selected}"
PASSES_WITH_SELECTION = "true {selected}"
LOGGER = "devbench.verification.request"
LINES = ("tests/test_one.py", "tests/test_two.py::test a")


def fallback_line(reason: str) -> str:
    return f"[VERIFICATION_FALLBACK] unit={FIRST_UNIT} repo={surfaces.REPO} reason={reason}"


def write(repo: Path, relpath: str, text: str = "x\n") -> None:
    path = repo / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def selector(counter: Path, *lines: str, keep_input: Path | None = None, exit_code: int = 0) -> str:
    """A selector that notes each run in ``counter``, optionally keeps what it read, and prints ``lines``."""
    keep = f"cat > {keep_input}" if keep_input is not None else "cat > /dev/null"
    printed = "".join(f"echo {shlex.quote(line)}; " for line in lines)
    return sh(f"{keep}; echo run >> {counter}; {printed}exit {exit_code}")


def fast_command(record: Path) -> str:
    """A fast command that takes the selection and notes in ``record`` the arguments it was run with."""
    return f"sh -c 'echo run \"$@\" >> {record}' sh {{selected}}"


def fallbacks_logged(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage() for record in caplog.records if record.name == LOGGER and record.levelno == logging.WARNING
    ]


def assert_the_full_request_of_the_commit_check(
    check: CommitCheck,
    resolution: FastResolution,
    reason: str,
    *,
    fallback: bool,
    commands: tuple[str, ...] = ("true",),
) -> None:
    """The resolution is for ``reason`` and holds the very request the commit check makes for the same tree."""
    assert (resolution.reason, resolution.fallback) == (reason, fallback)
    assert resolution.request.tier == "full"
    assert resolution.request.commands == commands
    assert resolution.request.selection is None
    commit_key = keyed_state(check.request()).key.digest
    assert keyed_state(resolution.request, resolution.state).key.digest == commit_key


@dataclass(frozen=True)
class Fallback:
    """A way to fall back: the reason, the configuration that causes it, and what else the test arranges."""

    reason: str
    config: Callable[[Path], dict[str, Any]]
    resolve: dict[str, Any] = field(default_factory=dict)
    prepare: Callable[[Path], None] = lambda repo: None
    selector_raises: str | None = None


FALLBACKS = [
    Fallback(
        constants.VERIFICATION_FALLBACK_SELECTOR_NOT_DECLARED,
        lambda tmp: {"fast": [TAKES_SELECTION]},
    ),
    Fallback(
        constants.VERIFICATION_FALLBACK_SELECTOR_START_FAILED,
        lambda tmp: {"fast": [TAKES_SELECTION], "select": "no-such-selector-tool"},
    ),
    Fallback(
        constants.VERIFICATION_FALLBACK_SELECTOR_FAILED,
        lambda tmp: {"fast": [TAKES_SELECTION], "select": selector(tmp / "n", "tests/one", exit_code=3)},
    ),
    Fallback(
        constants.VERIFICATION_FALLBACK_SELECTOR_EMPTY,
        lambda tmp: {"fast": [TAKES_SELECTION], "select": selector(tmp / "n")},
    ),
    Fallback(
        constants.VERIFICATION_FALLBACK_SELECTOR_OUTPUT_INVALID,
        lambda tmp: {"fast": [TAKES_SELECTION], "select": sh("cat > /dev/null; printf '\\377\\n'")},
    ),
    Fallback(
        constants.VERIFICATION_FALLBACK_SELECTOR_TIMEOUT,
        lambda tmp: {"fast": [TAKES_SELECTION], "select": selector(tmp / "n", "tests/one")},
        selector_raises=constants.VERIFICATION_FALLBACK_SELECTOR_TIMEOUT,
    ),
    Fallback(
        constants.VERIFICATION_FALLBACK_CHANGED_PATHS_UNAVAILABLE,
        lambda tmp: {"fast": [TAKES_SELECTION], "select": selector(tmp / "n", "tests/one")},
        prepare=lambda repo: write(repo, "two\nlines.txt"),
    ),
    Fallback(
        constants.VERIFICATION_FALLBACK_NO_APPLICABLE_COMMANDS,
        lambda tmp: {"fast": [TAKES_SELECTION], "select": selector(tmp / "n", "tests/one")},
        resolve={"task_type": "docs", "production_rows": False},
    ),
]


def test_every_fallback_reason_has_a_case() -> None:
    assert {case.reason for case in FALLBACKS} == set(constants.VERIFICATION_FALLBACK_REASONS)
    assert len(FALLBACKS) == len(constants.VERIFICATION_FALLBACK_REASONS) == 8


@pytest.mark.parametrize("case", FALLBACKS, ids=lambda case: case.reason)
def test_each_fallback_resolves_to_the_full_request_of_the_commit_check_and_is_logged_once(
    make_check: MakeCheck, tmp_path: Path, caplog: pytest.LogCaptureFixture, case: Fallback
) -> None:
    check = make_check(**case.config(tmp_path))
    case.prepare(check.repo)
    selector_stops = (
        contextlib.nullcontext()
        if case.selector_raises is None
        else mock.patch.object(request_module, "run_selector", side_effect=SelectionFallbackError(case.selector_raises))
    )

    with caplog.at_level(logging.WARNING), selector_stops:
        resolution = check.resolve(**case.resolve)

    assert_the_full_request_of_the_commit_check(check, resolution, case.reason, fallback=True)
    assert fallbacks_logged(caplog) == [fallback_line(case.reason)]


def test_a_changed_path_with_a_newline_stops_before_the_selector_is_started(
    make_check: MakeCheck, tmp_path: Path
) -> None:
    counter = tmp_path / "selector.count"
    check = make_check(fast=[TAKES_SELECTION], select=selector(counter, "tests/one"))
    write(check.repo, "two\nlines.txt")

    resolution = check.resolve()

    assert resolution.reason == constants.VERIFICATION_FALLBACK_CHANGED_PATHS_UNAVAILABLE
    assert executions(counter) == 0


def test_a_repository_with_no_commit_falls_back_because_its_changed_paths_cannot_be_listed(
    tmp_path: Path, make_check: MakeCheck
) -> None:
    check = make_check(fast=[TAKES_SELECTION], select=sh("echo tests/one"), escalate_paths=["src/**"])
    fresh = tmp_path / "fresh"
    subprocess.run(["git", "init", "-q", str(fresh)], check=True)
    unborn = CommitCheck(fresh, check.workspace, check.config)

    resolution = unborn.resolve()

    assert resolution.reason == constants.VERIFICATION_FALLBACK_CHANGED_PATHS_UNAVAILABLE
    assert resolution.request.tier == "full"


def test_the_log_line_holds_the_fixed_fields_and_nothing_the_selector_printed(
    make_check: MakeCheck, caplog: pytest.LogCaptureFixture
) -> None:
    printed = "leak" * 4
    check = make_check(fast=[TAKES_SELECTION], select=sh(f"echo {printed}; echo {printed} >&2; exit 4"))

    with caplog.at_level(logging.DEBUG):
        check.resolve()

    assert fallbacks_logged(caplog) == [fallback_line("selector_failed")]
    assert printed not in caplog.text


def test_a_fallback_leaves_one_full_record_that_the_commit_check_uses_without_running_again(
    make_check: MakeCheck, tmp_path: Path
) -> None:
    counter = tmp_path / "full.count"
    check = make_check(commands=(count_to(counter),), fast=[TAKES_SELECTION], select=sh("exit 3"))
    write(check.repo, "src/app.py")

    resolution = check.resolve()
    outcome = check.serve(resolution)
    subprocess.run(["git", "-C", str(check.repo), "add", "-A"], check=True)
    check.call()

    assert outcome.stored is not None
    assert (outcome.stored.record.tier, outcome.stored.record.result) == ("full", "pass")
    assert executions(counter) == 1
    assert check.results() == ["pass"]


def test_a_cached_full_pass_answers_a_fast_request_that_falls_back_with_no_command_run(
    make_check: MakeCheck, tmp_path: Path
) -> None:
    counter = tmp_path / "full.count"
    check = make_check(commands=(count_to(counter),), fast=[TAKES_SELECTION])
    check.record_as_another_consumer()

    resolution = check.resolve()
    outcome = check.serve(resolution)

    assert resolution.reason == constants.VERIFICATION_FALLBACK_SELECTOR_NOT_DECLARED
    assert (outcome.cached, executions(counter)) == (True, 1)


def test_no_cache_carries_over_to_the_full_request_and_runs_it_again(make_check: MakeCheck, tmp_path: Path) -> None:
    counter = tmp_path / "full.count"
    check = make_check(commands=(count_to(counter),), fast=[TAKES_SELECTION])
    check.record_as_another_consumer()

    resolution = check.resolve(no_cache=True)
    outcome = check.serve(resolution)

    assert resolution.request.no_cache is True
    assert (outcome.cached, executions(counter)) == (False, 2)


def test_a_selected_request_runs_the_fast_commands_with_the_selector_lines_as_arguments(
    make_check: MakeCheck, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ran, counter = tmp_path / "fast.log", tmp_path / "selector.count"
    select = selector(counter, *LINES)
    check = make_check(fast=["true", fast_command(ran)], select=select)
    write(check.repo, "src/app.py")

    with caplog.at_level(logging.DEBUG):
        resolution = check.resolve()
    outcome = check.serve(resolution)

    assert (resolution.reason, resolution.fallback, resolution.request.tier) == ("selected", False, "fast")
    assert shlex.split(resolution.request.commands[1])[-2:] == list(LINES)
    assert outcome.stored is not None
    record = outcome.stored.record
    assert (record.result, record.tier, record.commands) == ("pass", "fast", list(resolution.request.commands))
    assert ran.read_text(encoding="utf-8") == f"run {LINES[0]} {LINES[1]}\n"
    assert resolution.request.selection == describe_selection(select, LINES)
    assert record.key_components["select_sha256"] == describe_selection(select, LINES).select_sha256
    assert executions(counter) == 1
    assert fallbacks_logged(caplog) == []


def test_the_selector_reads_the_paths_that_changed_since_head_and_a_command_without_the_placeholder_is_as_declared(
    make_check: MakeCheck, tmp_path: Path
) -> None:
    kept = tmp_path / "stdin"
    check = make_check(fast=["true", TAKES_SELECTION], select=selector(tmp_path / "n", "tests/one", keep_input=kept))
    write(check.repo, "README.md", "# Edited\n")
    write(check.repo, "src/new.py")

    resolution = check.resolve()

    assert kept.read_text(encoding="utf-8") == "README.md\nsrc/new.py\n"
    assert resolution.request.commands == ("true", "check-tool tests/one")


def test_a_fast_pass_leaves_no_full_record_and_the_two_tiers_never_share_a_key_directory(
    make_check: MakeCheck, tmp_path: Path
) -> None:
    check = make_check(fast=[PASSES_WITH_SELECTION], select=selector(tmp_path / "n", "tests/one"))

    resolution = check.resolve()
    outcome = check.serve(resolution)

    full_key = keyed_state(check.request()).key.digest
    assert outcome.key != full_key
    assert check.store().read_all(full_key) == []
    assert [directory.name for directory in check.key_directories()] == [outcome.key]
    check.record_as_another_consumer()
    assert len(check.key_directories()) == 2


def test_a_second_request_for_the_same_tree_runs_the_selector_again_and_is_answered_by_the_record(
    make_check: MakeCheck, tmp_path: Path
) -> None:
    ran, counter = tmp_path / "fast.log", tmp_path / "selector.count"
    check = make_check(fast=[fast_command(ran)], select=selector(counter, *LINES))

    first = check.serve(check.resolve())
    second = check.serve(check.resolve())

    assert (first.cached, second.cached) == (False, True)
    assert first.key == second.key
    assert (executions(counter), executions(ran)) == (2, 1)


def test_the_unit_that_asks_is_not_part_of_the_key_of_a_selected_request(make_check: MakeCheck, tmp_path: Path) -> None:
    check = make_check(fast=[TAKES_SELECTION], select=selector(tmp_path / "n", *LINES))

    keys = {keyed_state(check.resolve(unit_id=unit).request).key.digest for unit in (FIRST_UNIT, SECOND_UNIT)}

    assert len(keys) == 1


def test_a_changed_path_that_matches_an_escalation_glob_runs_the_full_tier_and_never_starts_the_selector(
    make_check: MakeCheck, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    counter = tmp_path / "selector.count"
    check = make_check(
        fast=[TAKES_SELECTION], select=selector(counter, "tests/one"), escalate_paths=["pyproject.toml", "src/**"]
    )
    write(check.repo, "docs/guide.md")
    write(check.repo, "src/deep/er/module.py")

    with caplog.at_level(logging.DEBUG):
        resolution = check.resolve()

    assert_the_full_request_of_the_commit_check(
        check, resolution, constants.VERIFICATION_REASON_ESCALATION, fallback=False
    )
    assert executions(counter) == 0
    assert fallbacks_logged(caplog) == []


def test_an_escalation_is_decided_before_the_selector_whatever_the_selector_would_say(
    make_check: MakeCheck, tmp_path: Path
) -> None:
    counter = tmp_path / "selector.count"
    check = make_check(fast=[TAKES_SELECTION], select=selector(counter, exit_code=9), escalate_paths=["pyproject.toml"])
    write(check.repo, "pyproject.toml")

    resolution = check.resolve()

    assert resolution.reason == constants.VERIFICATION_REASON_ESCALATION
    assert executions(counter) == 0


def test_a_change_that_matches_no_escalation_glob_is_selected(make_check: MakeCheck, tmp_path: Path) -> None:
    counter = tmp_path / "selector.count"
    check = make_check(fast=[TAKES_SELECTION], select=selector(counter, "tests/one"), escalate_paths=["src/**"])
    write(check.repo, "docs/guide.md")

    resolution = check.resolve()

    assert (resolution.reason, resolution.request.tier) == (constants.VERIFICATION_REASON_SELECTED, "fast")
    assert executions(counter) == 1


def test_an_escalation_glob_that_git_rejects_is_a_fallback_and_not_a_crash(
    make_check: MakeCheck, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    check = make_check(fast=["true"], escalate_paths=["../outside"])

    with caplog.at_level(logging.WARNING):
        resolution = check.resolve()

    assert_the_full_request_of_the_commit_check(
        check, resolution, constants.VERIFICATION_FALLBACK_CHANGED_PATHS_UNAVAILABLE, fallback=True
    )
    assert fallbacks_logged(caplog) == [fallback_line(constants.VERIFICATION_FALLBACK_CHANGED_PATHS_UNAVAILABLE)]


def test_a_fast_tier_that_needs_neither_the_changed_paths_nor_a_selector_pays_for_neither(
    make_check: MakeCheck, caplog: pytest.LogCaptureFixture
) -> None:
    check = make_check(fast=["true", "true"])
    nothing = AssertionError("listed or selected although nothing needed it")

    with (
        mock.patch.object(request_module, "changed_paths", side_effect=nothing),
        mock.patch.object(request_module, "run_selector", side_effect=nothing),
        mock.patch.object(request_module, "code_state_of", side_effect=nothing),
        caplog.at_level(logging.DEBUG),
    ):
        resolution = check.resolve()

    assert (resolution.reason, resolution.request.tier, resolution.state) == ("unselected", "fast", None)
    assert resolution.request.commands == ("true", "true")
    assert resolution.request.selection is None
    assert fallbacks_logged(caplog) == []


def test_a_docs_unit_with_no_production_row_runs_only_the_commands_that_take_no_selection(
    make_check: MakeCheck, tmp_path: Path
) -> None:
    counter = tmp_path / "selector.count"
    check = make_check(fast=["lint-tool", TAKES_SELECTION], select=selector(counter, "tests/one"))
    nothing = AssertionError("the changed paths were listed for a unit whose policy takes no selection")

    with mock.patch.object(request_module, "changed_paths", side_effect=nothing):
        resolution = check.resolve(task_type="docs", production_rows=False)

    assert (resolution.reason, resolution.request.tier) == ("unselected", "fast")
    assert resolution.request.commands == ("lint-tool",)
    assert executions(counter) == 0


def test_a_docs_unit_with_a_production_row_is_selected_like_any_other(make_check: MakeCheck, tmp_path: Path) -> None:
    counter = tmp_path / "selector.count"
    check = make_check(fast=["lint-tool", TAKES_SELECTION], select=selector(counter, "tests/one"))

    resolution = check.resolve(task_type="docs", production_rows=True)

    assert (resolution.reason, resolution.request.commands) == ("selected", ("lint-tool", "check-tool tests/one"))


def test_a_docs_unit_still_escalates_when_the_listing_is_needed_only_for_escalation(
    make_check: MakeCheck, tmp_path: Path
) -> None:
    counter = tmp_path / "selector.count"
    check = make_check(
        fast=["lint-tool", TAKES_SELECTION], select=selector(counter, "tests/one"), escalate_paths=["pyproject.toml"]
    )
    write(check.repo, "pyproject.toml")

    resolution = check.resolve(task_type="docs", production_rows=False)

    assert resolution.reason == constants.VERIFICATION_REASON_ESCALATION
    assert executions(counter) == 0


@pytest.mark.parametrize(
    ("config", "resolve"),
    [
        (lambda counter: {"fast": ["true"]}, {}),
        (
            lambda counter: {"fast": ["true", TAKES_SELECTION], "select": selector(counter, "tests/one")},
            {"task_type": "docs", "production_rows": False},
        ),
    ],
    ids=["no-selector-declared", "docs-unit-without-production-rows"],
)
def test_a_change_that_matches_no_escalation_glob_and_needs_no_selection_runs_the_kept_commands_as_declared(
    make_check: MakeCheck, tmp_path: Path, config: Callable[[Path], dict[str, Any]], resolve: dict[str, Any]
) -> None:
    counter = tmp_path / "selector.count"
    check = make_check(**config(counter), escalate_paths=["src/**"])
    write(check.repo, "docs/guide.md")

    with mock.patch.object(service, "compute_code_state", wraps=service.compute_code_state) as states:
        resolution = check.resolve(**resolve)
        outcome = check.serve(resolution)

    assert (resolution.reason, resolution.fallback) == ("unselected", False)
    assert resolution.request.tier == "fast"
    assert resolution.request.commands == ("true",)
    assert resolution.request.selection is None
    assert resolution.state is not None
    assert executions(counter) == 0
    assert (outcome.cached, states.call_count) == (False, 2)


@pytest.mark.parametrize(
    ("declared", "expected"),
    [({"select_timeout": 7}, 7), ({}, constants.VERIFICATION_SELECT_TIMEOUT_DEFAULT_SECONDS)],
    ids=["declared", "default"],
)
def test_the_selector_is_given_the_declared_time_bound_or_the_default(
    make_check: MakeCheck, tmp_path: Path, declared: dict[str, int], expected: int
) -> None:
    check = make_check(fast=[TAKES_SELECTION], select=selector(tmp_path / "n", "tests/one"), **declared)

    with mock.patch.object(request_module, "run_selector", wraps=request_module.run_selector) as run:
        resolution = check.resolve()

    assert resolution.reason == constants.VERIFICATION_REASON_SELECTED
    assert run.call_args.kwargs["timeout_seconds"] == expected


def test_a_fast_request_that_runs_computes_the_state_twice_and_one_that_a_record_answers_once(
    make_check: MakeCheck, tmp_path: Path
) -> None:
    check = make_check(
        fast=[PASSES_WITH_SELECTION], select=selector(tmp_path / "n", "tests/one"), escalate_paths=["src/**"]
    )

    with mock.patch.object(service, "compute_code_state", wraps=service.compute_code_state) as states:
        first = check.serve(check.resolve())
        ran_calls = states.call_count
        states.reset_mock()
        second = check.serve(check.resolve())

    assert (first.cached, ran_calls) == (False, 2)
    assert (second.cached, states.call_count) == (True, 1)


@pytest.mark.parametrize(
    "config",
    [
        {"fast": [TAKES_SELECTION], "select": sh("exit 3")},
        {"fast": [PASSES_WITH_SELECTION], "select": sh("echo tests/one"), "escalate_paths": ["src/**"]},
    ],
    ids=["failing-selector", "escalation"],
)
def test_a_fast_request_that_runs_the_full_tier_computes_the_state_twice_as_well(
    make_check: MakeCheck, config: dict[str, Any]
) -> None:
    check = make_check(**config)
    write(check.repo, "src/app.py")

    with mock.patch.object(service, "compute_code_state", wraps=service.compute_code_state) as states:
        outcome = check.serve(check.resolve())

    assert (outcome.cached, states.call_count) == (False, 2)


def test_the_key_the_resolver_decided_on_is_the_key_the_run_records(make_check: MakeCheck, tmp_path: Path) -> None:
    check = make_check(fast=[PASSES_WITH_SELECTION], select=selector(tmp_path / "n", "tests/one"))

    resolution = check.resolve()
    outcome = check.serve(resolution)

    assert outcome.key == keyed_state(resolution.request, resolution.state).key.digest
    assert outcome.stored is not None
    assert outcome.stored.record.key == outcome.key


def test_a_refusal_to_build_the_full_request_is_the_answer_of_a_fallback(make_check: MakeCheck) -> None:
    check = make_check(fast=[TAKES_SELECTION])
    refusal = "verification tier 'full' is not declared for org/repo-a"

    resolved = resolve_fast_request(
        check.fast_request(),
        settings=get_effective_verification(check.name, check.config),
        task_type=None,
        production_rows=True,
        build_full=lambda: refusal,
    )

    assert resolved == refusal


def test_a_code_state_that_cannot_be_computed_is_raised_and_is_not_a_fallback(make_check: MakeCheck) -> None:
    check = make_check(fast=[TAKES_SELECTION], select=sh("echo tests/one"))
    unmerge_a_path(check.repo)

    with pytest.raises(CodeStateError, match="unmerged"):
        check.resolve()
