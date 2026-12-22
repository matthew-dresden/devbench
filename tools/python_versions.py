#!/usr/bin/env python3
"""python_versions: the supported Python versions, read from pyproject.toml.

The ``Programming Language :: Python :: 3.N`` classifiers in ``[project]`` are
the single list of supported versions (spec 1 Section 4.5, D61). This tool
collects them, checks that they agree with ``requires-python``, and prints
them for CI: ``json`` prints the sorted list with no spaces (for example
``["3.12","3.13","3.14"]``) and ``lowest`` prints its first entry. Both
formats run every check first, so a bad ``pyproject.toml`` never prints a list.

Validation, in this order, stopping at the first failure:

1. the file is readable UTF-8 (``error: cannot read <PATH>: <reason>``);
2. it is TOML the parser accepts, including its own limits on nesting depth
   and integer size (``error: cannot parse <PATH>: <reason>``);
3. at least one ``3.N`` classifier exists;
4. the minor versions are contiguous (no gap between the lowest and highest);
5. ``requires-python`` is exactly ``>=3.N`` (a value that is not is shown as a
   JSON string, so it stays on one line);
6. that ``3.N`` is the lowest classifier.

Usage:
    python tools/python_versions.py --format {json,lowest} [--pyproject PATH]

``PATH`` defaults to ``pyproject.toml`` in the working directory.

Exit codes:
    0  the list (or its first entry) printed to stdout
    1  a validation, parse or read failure; one ``error: ...`` line on stderr,
       nothing on stdout
    2  a usage error (argparse)

Importable: ``parse_python_versions(text, source)`` is pure (TOML text in, the
sorted list out, or a ``PythonVersionsError`` whose ``str()`` is the stderr
line), so a caller, such as the merge gate (`release_ops.py merge`), can validate the ``pyproject.toml``
of a pull request head fetched from the API, with no temporary file.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path

DEFAULT_PYPROJECT = "pyproject.toml"

FORMAT_JSON = "json"
FORMAT_LOWEST = "lowest"

CLASSIFIER_PREFIX = "Programming Language :: Python :: "

# A minor version is 0, or one to three digits with no leading zero (3.0 to
# 3.999). Anything else, such as "3.012" or "3.1000", is not a 3.N classifier,
# and no longer run of digits ever reaches int().
_MINOR = r"(0|[1-9][0-9]{0,2})"
_CLASSIFIER = re.compile(re.escape(CLASSIFIER_PREFIX) + rf"3\.{_MINOR}")
_REQUIRES_PYTHON = re.compile(rf">=3\.{_MINOR}")


class PythonVersionsError(Exception):
    """A pyproject.toml that does not give a valid supported-versions list.

    ``str(exc)`` is the complete stderr line, ``error: `` prefix included and
    no trailing newline.
    """


def _compact_json(versions: list[str]) -> str:
    """Render the list the way ``--format json`` prints it: no spaces."""
    return json.dumps(versions, separators=(",", ":"))


def _classifier_minors(classifiers: object) -> list[int]:
    """The sorted, distinct N of every ``3.N`` classifier (``CLASSIFIER_PREFIX`` plus ``3.N``) in ``classifiers``.

    Anything that is not a list of strings (a missing key, a bare string, a
    table) yields no versions, and non-string members are ignored.
    """
    if not isinstance(classifiers, list):
        return []
    matches = (_CLASSIFIER.fullmatch(item) for item in classifiers if isinstance(item, str))
    return sorted({int(match.group(1)) for match in matches if match})


def parse_python_versions(text: str, source: str = DEFAULT_PYPROJECT) -> list[str]:
    """Return the supported ``3.N`` versions of a pyproject.toml, lowest first (numeric order).

    ``text`` is the file's content and ``source`` names it in the messages.
    Raises ``PythonVersionsError`` for the first failed check.
    """
    try:
        document = tomllib.loads(text)
    except (RecursionError, ValueError) as exc:
        # ValueError covers tomllib.TOMLDecodeError (malformed TOML) and int()
        # refusing an integer past its digit limit; RecursionError is nesting
        # past the interpreter's recursion limit. The reason is one line.
        raise PythonVersionsError(f"error: cannot parse {source}: {exc}") from exc

    project = document.get("project")
    if not isinstance(project, dict):
        project = {}

    minors = _classifier_minors(project.get("classifiers"))
    if not minors:
        raise PythonVersionsError(f'error: no "{CLASSIFIER_PREFIX}3.N" classifiers in {source}')

    versions = [f"3.{minor}" for minor in minors]
    if minors[-1] - minors[0] + 1 != len(minors):
        raise PythonVersionsError(f"error: supported versions are not contiguous: {_compact_json(versions)}")

    requires_python = project.get("requires-python", "")
    floor = _REQUIRES_PYTHON.fullmatch(requires_python) if isinstance(requires_python, str) else None
    if floor is None:
        # The value comes from a file anyone can edit: a JSON string keeps a line
        # break, a quote or an escape character from breaking out of this line.
        spec = json.dumps(str(requires_python), ensure_ascii=False)
        raise PythonVersionsError(f'error: requires-python {spec} is not of the form ">=3.N"')
    if int(floor.group(1)) != minors[0]:
        raise PythonVersionsError(
            f'error: lowest classifier {versions[0]} does not match requires-python "{requires_python}"'
        )
    return versions


def _read_text(path: str) -> str:
    """Read ``path`` as UTF-8, or raise the ``cannot read`` error with the reason the system gives."""
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise PythonVersionsError(f"error: cannot read {path}: {exc.strerror}") from exc
    except UnicodeDecodeError as exc:
        raise PythonVersionsError(f"error: cannot read {path}: {exc.reason}") from exc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python_versions",
        description="Print the supported Python versions declared by the classifiers of a pyproject.toml.",
    )
    parser.add_argument(
        "--format",
        required=True,
        choices=(FORMAT_JSON, FORMAT_LOWEST),
        help="json prints the sorted list with no spaces; lowest prints its first entry",
    )
    parser.add_argument(
        "--pyproject",
        default=DEFAULT_PYPROJECT,
        help=f"path to pyproject.toml (default: {DEFAULT_PYPROJECT})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        versions = parse_python_versions(_read_text(args.pyproject), source=args.pyproject)
    except PythonVersionsError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(_compact_json(versions) if args.format == FORMAT_JSON else versions[0])
    return 0


if __name__ == "__main__":
    sys.exit(main())
