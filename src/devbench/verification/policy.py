"""The task-type policy of the fast tier: which fast commands may run for a unit, and whether the selector is used.

The policy is a pure function of three inputs the caller reads: the unit's task type, whether its Changes Manifest
has a production row, and the declared fast commands, each marked with whether it takes the selector's lines. A unit
that cannot change production code (a ``docs`` or ``chore`` unit with no production row) has no use for a selection of
tests, so the commands that take one are left out and the selector never runs; every other unit, a type that is absent
or not known included, is decided as the strictest type and keeps every command.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from devbench.constants import VERIFICATION_PRODUCTION_FREE_TASK_TYPES


@dataclass(frozen=True)
class FastCommand:
    """One declared fast command and whether it holds the placeholder that the selector's lines replace."""

    text: str
    takes_selection: bool


@dataclass(frozen=True)
class PolicyDecision:
    """The fast commands that may run, in their declared order, and whether the selector is used for them.

    ``selection`` is true when at least one command that may run takes the selector's lines.
    """

    commands: tuple[FastCommand, ...]
    selection: bool


def decide(task_type: str | None, production_rows: bool, commands: Sequence[FastCommand]) -> PolicyDecision:
    """The fast commands that may run for a unit of ``task_type`` whose Manifest has (or has not) a production row.

    Args:
        task_type: The unit's declared task type; ``None`` or a type that is not known is decided as the default one.
        production_rows: Whether the Changes Manifest holds at least one production-source row.
        commands: The declared fast commands in order.
    """
    leaves_selection_out = task_type in VERIFICATION_PRODUCTION_FREE_TASK_TYPES and not production_rows
    kept = tuple(command for command in commands if not (leaves_selection_out and command.takes_selection))
    return PolicyDecision(commands=kept, selection=any(command.takes_selection for command in kept))
