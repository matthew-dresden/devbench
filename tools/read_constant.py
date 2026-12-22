#!/usr/bin/env python3
"""read_constant: print one string constant of a Python module without importing it.

Parses the module with ``ast``, finds the top-level assignment ``NAME: str = "<literal>"``
or ``NAME = "<literal>"``, and prints its value and a newline to stdout. The module is
never imported or executed, so the lookup is safe on any file and needs no environment.
The Makefile reads the pinned gitleaks version this way (spec 1 section 4.5, D47).

Usage:
    python tools/read_constant.py NAME [--path PATH]

    PATH defaults to src/devbench/constants.py, relative to the working directory, and
    is echoed exactly as given in every message.

Exit codes:
    0  the value of NAME was printed to stdout
    1  one line on stderr, nothing on stdout, one of:
         error: cannot read <PATH>: <reason>
         error: cannot parse <PATH>: <reason>
         error: <NAME> not found in <PATH>
         error: <NAME> in <PATH> is not a string literal
    2  usage error (argparse)
"""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

DEFAULT_PATH = "src/devbench/constants.py"

EXIT_SUCCESS = 0
EXIT_FAILURE = 1


class ConstantError(Exception):
    """A lookup that failed; the text is the message written to stderr after ``error: ``."""


def _read_source(path: str) -> str:
    """Return the text of ``path`` decoded as UTF-8, or raise ConstantError."""
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ConstantError(f"cannot read {path}: {exc.strerror}") from exc
    except UnicodeDecodeError as exc:
        raise ConstantError(f"cannot read {path}: not valid UTF-8 ({exc.reason})") from exc


def _parse_source(source: str, path: str) -> ast.Module:
    """Parse the whole of ``source``, or raise ConstantError; ``path`` only labels errors.

    Besides SyntaxError, ``ast.parse`` fails with RecursionError or MemoryError ("Parser stack
    overflowed") on a source that is nested too deeply, and with ValueError on a source it
    rejects outright. All of them mean the file cannot be parsed, so none escapes as a traceback.
    """
    try:
        return ast.parse(source, filename=path)
    except SyntaxError as exc:
        raise ConstantError(f"cannot parse {path}: {exc}") from exc
    except (RecursionError, MemoryError, ValueError) as exc:
        reason = f"the parser could not process this source ({type(exc).__name__})"
        raise ConstantError(f"cannot parse {path}: {reason}") from exc


def _assignment_parts(node: ast.stmt) -> tuple[list[ast.expr], ast.expr | None]:
    """Return the targets and the value of an assignment; any other statement has no targets.

    ``NAME: type`` with no value binds nothing, so its value is None.
    """
    if isinstance(node, ast.Assign):
        return node.targets, node.value
    if isinstance(node, ast.AnnAssign):
        return [node.target], node.value
    return [], None


def _find_assigned_value(tree: ast.Module, name: str) -> ast.expr | None:
    """Return the value that the last top-level assignment of ``name`` gives it, or None.

    Only module-body ``NAME = value`` and ``NAME: type = value`` statements count. When
    ``name`` is assigned more than once the last one wins, as it does when the module
    is imported.
    """
    found: ast.expr | None = None
    for node in tree.body:
        targets, value = _assignment_parts(node)
        if value is not None and any(isinstance(target, ast.Name) and target.id == name for target in targets):
            found = value
    return found


def read_constant(name: str, path: str) -> str:
    """Return the string literal assigned to ``name`` at the top level of ``path``.

    Raises ConstantError when the file cannot be read or parsed, when ``name`` is not
    assigned at the top level, or when its value is anything but a plain string literal.
    """
    tree = _parse_source(_read_source(path), path)
    value = _find_assigned_value(tree, name)
    if value is None:
        raise ConstantError(f"{name} not found in {path}")
    if not (isinstance(value, ast.Constant) and isinstance(value.value, str)):
        raise ConstantError(f"{name} in {path} is not a string literal")
    return value.value


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="read_constant",
        description="Print a string constant of a Python module, parsed with ast and never imported.",
    )
    parser.add_argument("name", help="top-level constant to read, for example GITLEAKS_VERSION")
    parser.add_argument(
        "--path",
        default=DEFAULT_PATH,
        help=f"Python module to read (default: {DEFAULT_PATH})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        value = read_constant(args.name, args.path)
    except ConstantError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    print(value)
    return EXIT_SUCCESS


if __name__ == "__main__":
    sys.exit(main())
