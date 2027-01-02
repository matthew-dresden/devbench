"""The task-type policy of the fast tier: which fast commands may run, and whether the selector is used for them."""

from __future__ import annotations

import pytest

from devbench.constants import (
    TASK_TYPE_BEHAVIOR_FIX,
    TASK_TYPE_CHORE,
    TASK_TYPE_DOCS,
    TASK_TYPE_FEATURE,
    TASK_TYPE_REFACTOR,
    TASK_TYPE_TEST_ONLY,
    VALID_TASK_TYPES,
)
from devbench.verification.policy import FastCommand, decide

LINT = FastCommand("lint-tool", takes_selection=False)
SELECTED = FastCommand("check-tool {selected}", takes_selection=True)
TYPES = FastCommand("types-tool", takes_selection=False)
DECLARED = (LINT, SELECTED, TYPES)
EVERYTHING = ("lint-tool", "check-tool {selected}", "types-tool")
WITHOUT_A_SELECTION = ("lint-tool", "types-tool")

# Task type, whether the Changes Manifest has a production row, the commands that may run, whether the selector runs.
TABLE = [
    pytest.param(TASK_TYPE_DOCS, False, WITHOUT_A_SELECTION, False, id="docs-without-production-rows"),
    pytest.param(TASK_TYPE_DOCS, True, EVERYTHING, True, id="docs-with-production-rows"),
    pytest.param(TASK_TYPE_CHORE, False, WITHOUT_A_SELECTION, False, id="chore-without-production-rows"),
    pytest.param(TASK_TYPE_CHORE, True, EVERYTHING, True, id="chore-with-production-rows"),
    pytest.param(TASK_TYPE_TEST_ONLY, False, EVERYTHING, True, id="test-only-without-production-rows"),
    pytest.param(TASK_TYPE_TEST_ONLY, True, EVERYTHING, True, id="test-only-with-production-rows"),
    pytest.param(TASK_TYPE_REFACTOR, False, EVERYTHING, True, id="refactor-without-production-rows"),
    pytest.param(TASK_TYPE_REFACTOR, True, EVERYTHING, True, id="refactor-with-production-rows"),
    pytest.param(TASK_TYPE_BEHAVIOR_FIX, False, EVERYTHING, True, id="behavior-fix-without-production-rows"),
    pytest.param(TASK_TYPE_BEHAVIOR_FIX, True, EVERYTHING, True, id="behavior-fix-with-production-rows"),
    pytest.param(TASK_TYPE_FEATURE, False, EVERYTHING, True, id="feature-without-production-rows"),
    pytest.param(TASK_TYPE_FEATURE, True, EVERYTHING, True, id="feature-with-production-rows"),
]


def test_the_table_has_a_row_for_each_task_type_and_both_manifest_cases() -> None:
    covered = {(row.values[0], row.values[1]) for row in TABLE}

    assert covered == {(task_type, rows) for task_type in VALID_TASK_TYPES for rows in (False, True)}
    assert len(TABLE) == 2 * len(VALID_TASK_TYPES) == 12


@pytest.mark.parametrize(("task_type", "production_rows", "commands", "selection"), TABLE)
def test_the_policy_table(task_type: str, production_rows: bool, commands: tuple[str, ...], selection: bool) -> None:
    decision = decide(task_type, production_rows, DECLARED)

    assert tuple(command.text for command in decision.commands) == commands
    assert decision.selection is selection


@pytest.mark.parametrize("production_rows", [False, True])
@pytest.mark.parametrize("task_type", [None, "", "no-such-type", "Docs", "docs "], ids=repr)
def test_an_absent_or_unknown_task_type_is_decided_as_behavior_fix(
    task_type: str | None, production_rows: bool
) -> None:
    decision = decide(task_type, production_rows, DECLARED)

    assert decision == decide(TASK_TYPE_BEHAVIOR_FIX, production_rows, DECLARED)
    assert tuple(command.text for command in decision.commands) == EVERYTHING
    assert decision.selection is True


def test_the_commands_that_stay_keep_their_declared_order() -> None:
    reversed_commands = tuple(reversed(DECLARED))

    decision = decide(TASK_TYPE_DOCS, False, reversed_commands)

    assert decision.commands == (TYPES, LINT)


def test_a_docs_type_with_only_commands_that_take_a_selection_is_left_with_none() -> None:
    decision = decide(TASK_TYPE_DOCS, False, (SELECTED, FastCommand("other {selected}", takes_selection=True)))

    assert decision.commands == ()
    assert decision.selection is False


def test_no_declared_command_gives_an_empty_decision_for_every_type() -> None:
    for task_type in (*sorted(VALID_TASK_TYPES), None):
        decision = decide(task_type, True, ())

        assert (decision.commands, decision.selection) == ((), False)


def test_commands_that_take_no_selection_never_start_the_selector() -> None:
    decision = decide(TASK_TYPE_FEATURE, True, (LINT, TYPES))

    assert decision.commands == (LINT, TYPES)
    assert decision.selection is False


def test_only_docs_and_chore_are_left_without_the_commands_that_take_a_selection() -> None:
    left_out = {task_type for task_type in VALID_TASK_TYPES if decide(task_type, False, DECLARED).commands != DECLARED}

    assert left_out == {TASK_TYPE_DOCS, TASK_TYPE_CHORE}
