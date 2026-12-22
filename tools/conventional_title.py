#!/usr/bin/env python3
"""conventional_title: validate a pull request title as a conventional commit.

The merge-to-main workflow, through ``tools/release_ops.py merge``, uses the title of a pull
request into main as the squash commit subject on main, and validates it with this module. The
release workflow reads that subject with python-semantic-release (PSR) to choose the next
version. This tool accepts exactly the titles of one fixed grammar (spec 1 section 4.1)::

    <type>[(<scope>)][!]: <subject>

``type`` is one of ``allowed_tags`` from ``[tool.semantic_release.commit_parser_options]``
in pyproject.toml, in the configured order. ``scope`` matches ``[a-z0-9][a-z0-9._/,-]*``.
``subject`` starts and ends with a non-whitespace character. No control character may
appear anywhere, and the title has at most MAX_TITLE_LENGTH characters. Every accepted
title matches PSR's conventional-commit header regex with the same type, scope and
breaking flag.

The checks run in this order and stop at the first failure: empty, control character,
length, header shape, type allowed, scope, subject, ambiguity, breaking subject, skip
directive, em dash. A valid title gets a bump: ``breaking`` for ``!``, else ``minor`` for
``minor_tags``, else ``patch`` for ``patch_tags``, else ``none``.

Four checks go beyond the section 4.1 grammar. The first two make PSR read every accepted title
as the type, scope and bump this tool reports. E-TITLE-09 (ambiguity) refuses a subject that
would make PSR read another scope. E-TITLE-10 (breaking subject) refuses a subject that starts
with ``BREAKING CHANGE:`` or ``BREAKING-CHANGE:``, which PSR reads as a breaking change whatever
the type. The last two keep the release itself intact, because the title is the squash commit
subject. E-TITLE-11 (skip directive) refuses a title that holds a GitHub skip directive in any
letter case, because GitHub starts no ``push`` workflow for such a commit, so the release
workflow would not run for the merge. E-TITLE-12 (em dash) refuses a title that holds an em
dash, because PSR copies the title into ``CHANGELOG.md``, where this repository allows none.

Usage:
    python3 tools/conventional_title.py (--title TITLE | --title-env NAME) [--pyproject PATH]
    make check-title TITLE="feat(scope): subject"

    PATH defaults to pyproject.toml in the current directory. ``--title-env`` reads the
    title from the environment variable NAME, so a title that starts with ``-`` is never
    parsed as an option.

Exit codes:
    0  the title is valid: ``valid: <title>`` and ``bump: <bump>`` on stdout
    1  the title is invalid: the reason, an ``expected:`` line and an ``allowed types:``
       line on stderr
    2  usage error (argparse), or ``--title-env`` names an unset variable
    3  config error: ``config error: <reason>`` on stderr, for a pyproject.toml that is
       missing, unreadable, not valid TOML (including a parser limit such as nesting too
       deep), or whose rules are missing or malformed; also a valid title whose verdict
       cannot be appended to the step summary (see below)

Under GitHub Actions (``GITHUB_ACTIONS=true``) an invalid title also prints a
``::error title=PR title::<reason>`` annotation on stdout, with ``%``, CR and LF escaped
as GitHub requires, and whenever ``GITHUB_STEP_SUMMARY`` names a file the verdict is
appended to it; both go through ``report_to_github``. If that append fails, one
``error: cannot write GITHUB_STEP_SUMMARY <path>: <reason>`` line follows the verdict on
stderr: a valid title then exits 3 and an invalid title still exits 1.

Tag entries copied from pyproject.toml into a config error are untrusted, so they are always
rendered by ``json.dumps``: one line of ASCII with quotes and escapes, never a raw control
character.
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import re
import sys
import tomllib
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_TITLE_LENGTH = 100
DEFAULT_PYPROJECT = Path("pyproject.toml")

EXIT_VALID = 0
EXIT_INVALID = 1
EXIT_USAGE = 2
EXIT_CONFIG = 3

BUMP_BREAKING = "breaking"
BUMP_MINOR = "minor"
BUMP_PATCH = "patch"
BUMP_NONE = "none"

PROG = "conventional_title.py"
# --help is the section 14.1 text at any terminal width: argparse would otherwise wrap the
# usage line and the option help to the terminal, so both are fixed here.
_USAGE = f"{PROG} [-h] (--title TITLE | --title-env NAME) [--pyproject PATH]"
_HELP_WIDTH = 80
_OPTIONS_PATH = ("tool", "semantic_release", "commit_parser_options")
OPTIONS_TABLE = f"[{'.'.join(_OPTIONS_PATH)}]"

# The pieces of the section 4.1 grammar. Each is stated once and shared by the compiled
# grammar and by the failure diagnosis, so the two cannot drift apart.
SCOPE_PATTERN = r"[a-z0-9][a-z0-9._/,-]*"
SUBJECT_PATTERN = r"\S(?:.*\S)?"
TAG_PATTERN = r"[a-z]+"
CONTROL_CATEGORY = "Cc"

# E-TITLE-09 (a rule beyond the section 4.1 grammar). With a scope, PSR's header regex
# (python-semantic-release) ends the scope at the LAST ")" that is followed by an optional
# "!" and then ":" and whitespace. A subject that holds such a sequence would be parsed with
# another scope and possibly another breaking flag than this grammar gives it, so the
# sequence is rejected. That keeps every accepted title parsing under PSR's regex as the
# same type, scope and breaking flag (AC-7). A title without a scope is unaffected, because
# the regex's optional scope group has no "(" to start from.
AMBIGUOUS_SUBJECT = re.compile(r"\)!?:\s")

# E-TITLE-10 (a second rule beyond the section 4.1 grammar). python-semantic-release 10.7.0,
# semantic_release/commit_parser/util.py, ``breaking_re``: PSR applies it with ``.match`` to the
# parsed subject (after it strips a trailing "(#n)") and to every body paragraph, and a match
# makes the commit a MAJOR bump whatever its type. A subject that starts with it would release a
# different version than the bump this tool prints, so the same pattern, applied with ``.match``,
# refuses it. The refusal holds even when the description after the colon is empty. The pattern
# is case sensitive (PSR compiles it with the UNICODE flag only), so "Breaking change:" is fine.
PSR_BREAKING_CHANGE = re.compile(r"BREAKING[ -]CHANGE:\s?(.*)")

# E-TITLE-11 (a third rule beyond the section 4.1 grammar). GitHub documentation, "Skipping
# workflow runs": a push event whose head commit message contains one of these starts no
# workflow, and the title of a pull request into main is the squash commit subject. A merge
# titled with one would never run the release workflow, with no failure anywhere. They are
# matched anywhere in the title, in any letter case. This one tuple is the single source for the
# check and for its message, and the tests import it.
SKIP_DIRECTIVES = ("[skip ci]", "[ci skip]", "[no ci]", "[skip actions]", "[actions skip]")

# E-TITLE-12 (a fourth rule beyond the section 4.1 grammar). The generated CHANGELOG.md copies
# the title, and this repository allows no em dash in a tracked file. The character is built
# from its code point so that this source holds none.
EM_DASH = chr(0x2014)

# A title read loosely, only to explain why the grammar rejected it: a word, an optional
# parenthesised scope that ends at the first ")" followed by an optional "!" and ":", an
# optional "!", a ":", and everything after the colon.
HEADER_SHAPE = re.compile(r"(?P<type>[^\s()!:]+)(?:\((?P<scope>.*?)\))?!?:(?P<rest>.*)")

INVALID_PREFIX = "invalid PR title: "
MSG_EMPTY = INVALID_PREFIX + "empty title"
MSG_CONTROL = INVALID_PREFIX + "title contains a control character (newline, tab or other)"
MSG_SHAPE = INVALID_PREFIX + 'title does not match "<type>[(<scope>)][!]: <subject>"'
MSG_SEPARATOR = INVALID_PREFIX + 'expected ": " and a subject after the type'
MSG_WHITESPACE = INVALID_PREFIX + "subject must not start or end with whitespace"
MSG_AMBIGUOUS = (
    INVALID_PREFIX + 'with a scope, the subject must not contain ")" followed by ":" or "!:" '
    "(release tooling would read the scope and breaking marker differently)"
)
MSG_BREAKING_SUBJECT = (
    INVALID_PREFIX + 'the subject must not start with "BREAKING CHANGE:" or "BREAKING-CHANGE:"; '
    'mark a breaking change with "!" before the colon'
)
MSG_SKIP_DIRECTIVE = (
    INVALID_PREFIX
    + "the title must not contain a GitHub skip directive ("
    + ", ".join(f'"{directive}"' for directive in SKIP_DIRECTIVES[:-1])
    + f' or "{SKIP_DIRECTIVES[-1]}"), because the release workflow would not run for the merge'
)
MSG_EM_DASH = INVALID_PREFIX + "the title must not contain an em dash; it is copied into the changelog"
EXPECTED_LINE = "expected: <type>[(<scope>)][!]: <subject>"

CONFIG_PREFIX = "config error: "
MSG_PYPROJECT_MISSING = CONFIG_PREFIX + "pyproject.toml not found"
_MSG_CANNOT_READ = CONFIG_PREFIX + "cannot read pyproject.toml: "
MSG_ALLOWED_MISSING = CONFIG_PREFIX + f"{OPTIONS_TABLE}.allowed_tags is missing or empty"

ACTIONS_VARIABLE = "GITHUB_ACTIONS"
SUMMARY_VARIABLE = "GITHUB_STEP_SUMMARY"
ANNOTATION_TITLE = "PR title"


class ConfigError(Exception):
    """The rules could not be loaded; the text is a ``config error: ...`` message (E-TITLE-20 to E-TITLE-24)."""


@dataclass(frozen=True)
class TitleRules:
    """The title types and which of them select a minor or patch bump; built only by ``load_rules``."""

    allowed_types: tuple[str, ...]
    minor_types: tuple[str, ...]
    patch_types: tuple[str, ...]


@dataclass(frozen=True)
class TitleVerdict:
    """The outcome of ``validate``; ``reason`` is one E-TITLE message when ``valid`` is false.

    The field is ``commit_type``, not ``type``, so it does not shadow a builtin.
    """

    valid: bool
    reason: str | None
    commit_type: str | None
    scope: str | None
    breaking: bool
    bump: str | None


def _read_toml(pyproject: Path) -> dict[str, Any]:
    """Parse ``pyproject`` as TOML, or raise ConfigError for a file that is missing, unreadable or not parsable."""
    try:
        with pyproject.open("rb") as handle:
            return tomllib.load(handle)
    except FileNotFoundError as exc:
        raise ConfigError(MSG_PYPROJECT_MISSING) from exc
    except OSError as exc:
        raise ConfigError(f"{_MSG_CANNOT_READ}{exc.strerror}") from exc
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{_MSG_CANNOT_READ}{exc.reason}") from exc
    except (ValueError, RecursionError) as exc:
        # A TOMLDecodeError is a ValueError. tomllib also lets two parser limits escape as
        # themselves: a ValueError for an integer of more than 4300 digits, a RecursionError
        # for nesting that is too deep. All of them mean the file cannot be parsed.
        raise ConfigError(f"{CONFIG_PREFIX}pyproject.toml is not valid TOML: {exc}") from exc


def _options_table(data: Mapping[str, Any]) -> Mapping[str, Any]:
    """The ``commit_parser_options`` table, or an empty one when it or a table above it is missing or not a table."""
    node: Any = data
    for key in _OPTIONS_PATH:
        node = node.get(key) if isinstance(node, dict) else None
    return node if isinstance(node, dict) else {}


def _allowed_tags(options: Mapping[str, Any]) -> list[str]:
    """``allowed_tags``: a non-empty list whose entries all match ``[a-z]+`` (E-TITLE-22 and E-TITLE-24)."""
    allowed = options.get("allowed_tags")
    if not isinstance(allowed, list) or not allowed:
        raise ConfigError(MSG_ALLOWED_MISSING)
    for tag in allowed:
        if not isinstance(tag, str) or re.fullmatch(TAG_PATTERN, tag) is None:
            raise ConfigError(f"{CONFIG_PREFIX}allowed_tags entry {json.dumps(str(tag))} must match {TAG_PATTERN}")
    return allowed


def _tags_within(options: Mapping[str, Any], key: str, allowed: Sequence[str]) -> tuple[str, ...]:
    """The tags under ``key``: empty when the key is missing, else a list of strings all in ``allowed`` (E-TITLE-23)."""
    tags = options.get(key, [])
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise ConfigError(f"{CONFIG_PREFIX}{key} must be a list of strings")
    unknown = [tag for tag in tags if tag not in allowed]
    if unknown:
        raise ConfigError(f"{CONFIG_PREFIX}{key} lists {json.dumps(unknown)} not in allowed_tags")
    return tuple(tags)


def load_rules(pyproject: Path) -> TitleRules:
    """Read the title rules from ``pyproject``, or raise ConfigError; never returns partial rules.

    Every failure to read or interpret the file is a ConfigError, and no other exception escapes.
    A value that is not a table anywhere on the way to ``commit_parser_options`` counts as
    ``allowed_tags`` missing. A missing ``minor_tags`` or ``patch_tags`` key is an empty tuple.
    The checks run in this order: E-TITLE-22, E-TITLE-24, then ``minor_tags`` and ``patch_tags``
    each for its type and then its subset of ``allowed_tags``.
    """
    options = _options_table(_read_toml(pyproject))
    allowed = _allowed_tags(options)
    return TitleRules(
        allowed_types=tuple(allowed),
        minor_types=_tags_within(options, "minor_tags", allowed),
        patch_types=_tags_within(options, "patch_tags", allowed),
    )


@functools.cache
def _grammar(allowed_types: tuple[str, ...]) -> re.Pattern[str]:
    """The section 4.1 grammar for ``allowed_types``: the type alternation in configured order."""
    alternation = "|".join(re.escape(commit_type) for commit_type in allowed_types)
    return re.compile(
        rf"(?P<type>{alternation})(?:\((?P<scope>{SCOPE_PATTERN})\))?(?P<breaking>!)?: (?P<subject>{SUBJECT_PATTERN})"
    )


def _rejected(reason: str) -> TitleVerdict:
    return TitleVerdict(valid=False, reason=reason, commit_type=None, scope=None, breaking=False, bump=None)


def _text_failure(title: str, *, enforce_length: bool) -> str | None:
    """E-TITLE-01 to E-TITLE-03: the checks that need no grammar, or None when the text passes."""
    if not title:
        return MSG_EMPTY
    if any(unicodedata.category(char) == CONTROL_CATEGORY for char in title):
        return MSG_CONTROL
    if enforce_length and len(title) > MAX_TITLE_LENGTH:
        return f"{INVALID_PREFIX}title is {len(title)} characters; the limit is {MAX_TITLE_LENGTH}"
    return None


def _release_failure(title: str) -> str | None:
    """E-TITLE-11 and E-TITLE-12, in this order: the checks that keep the release itself intact."""
    lowered = title.lower()
    if any(directive in lowered for directive in SKIP_DIRECTIVES):
        return MSG_SKIP_DIRECTIVE
    if EM_DASH in title:
        return MSG_EM_DASH
    return None


def _diagnose(title: str, rules: TitleRules) -> str:
    """Why the grammar rejected ``title``: E-TITLE-04 to E-TITLE-08, the first failing check."""
    shape = HEADER_SHAPE.fullmatch(title)
    if shape is None:
        return MSG_SHAPE
    commit_type = shape["type"]
    if commit_type not in rules.allowed_types:
        return f'{INVALID_PREFIX}type "{commit_type}" is not allowed'
    scope = shape["scope"]
    if scope is not None and re.fullmatch(SCOPE_PATTERN, scope) is None:
        return f'{INVALID_PREFIX}scope "{scope}" must match {SCOPE_PATTERN}'
    rest = shape["rest"]
    if not rest.startswith(" ") or not rest.strip():
        return MSG_SEPARATOR
    # The type, the scope and the separator are fine and the subject is not blank, so the
    # only way left for the grammar to fail is whitespace at either end of the subject.
    return MSG_WHITESPACE


def _bump(commit_type: str, breaking: bool, rules: TitleRules) -> str:
    if breaking:
        return BUMP_BREAKING
    if commit_type in rules.minor_types:
        return BUMP_MINOR
    if commit_type in rules.patch_types:
        return BUMP_PATCH
    return BUMP_NONE


def validate(title: str, rules: TitleRules, *, enforce_length: bool = True) -> TitleVerdict:
    """Validate ``title`` against ``rules``; pure, no I/O.

    ``enforce_length=False`` skips only the length check. It exists for a caller that validates
    a final squash string, which carries a ``(#n)`` suffix, as ``tools/release_ops.py merge``
    does; every other check still applies.
    """
    reason = _text_failure(title, enforce_length=enforce_length)
    if reason is not None:
        return _rejected(reason)
    match = _grammar(rules.allowed_types).fullmatch(title)
    if match is None:
        return _rejected(_diagnose(title, rules))
    commit_type = match["type"]
    scope = match["scope"]
    breaking = match["breaking"] is not None
    if scope is not None and AMBIGUOUS_SUBJECT.search(match["subject"]) is not None:
        return _rejected(MSG_AMBIGUOUS)
    if PSR_BREAKING_CHANGE.match(match["subject"]) is not None:
        return _rejected(MSG_BREAKING_SUBJECT)
    reason = _release_failure(title)
    if reason is not None:
        return _rejected(reason)
    return TitleVerdict(
        valid=True,
        reason=None,
        commit_type=commit_type,
        scope=scope,
        breaking=breaking,
        bump=_bump(commit_type, breaking, rules),
    )


def escape_annotation(message: str) -> str:
    """Escape ``message`` as workflow-command data: the percent sign first, then CR and LF.

    Public so ``release_ops.py`` escapes its annotations the same way.
    """
    return message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def report_to_github(lines: Sequence[str], *, error: str | None = None) -> bool:
    """Write the GitHub Actions side of a verdict: the error annotation, then the step summary.

    This is the one place that reads ``GITHUB_ACTIONS`` and ``GITHUB_STEP_SUMMARY``.
    ``error`` is the failure reason: it becomes a ``::error title=PR title::<reason>``
    annotation on stdout, only when ``GITHUB_ACTIONS`` is ``true``, escaped so it stays one
    line. ``lines`` are appended to the file named by ``GITHUB_STEP_SUMMARY`` whenever that
    variable is set, as an indented block so title text can never be read as Markdown.

    Returns False, after one ``error: cannot write ...`` line on stderr, when the summary
    could not be appended; the caller decides what that does to its exit code.
    """
    if error is not None and os.environ.get(ACTIONS_VARIABLE) == "true":
        print(f"::error title={ANNOTATION_TITLE}::{escape_annotation(error)}")
    summary_path = os.environ.get(SUMMARY_VARIABLE)
    if not summary_path:
        return True
    block = "".join(f"    {line}\n" for line in lines)
    try:
        with Path(summary_path).open("a", encoding="utf-8") as summary:
            summary.write(f"### {ANNOTATION_TITLE}\n\n{block}\n")
    except OSError as exc:
        print(f"error: cannot write {SUMMARY_VARIABLE} {summary_path}: {exc.strerror}", file=sys.stderr)
        return False
    return True


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        usage=_USAGE,
        description=(
            "Validate a pull request title as a conventional commit, the string that\n"
            "becomes the squash commit on main. Allowed types come from\n"
            f"{OPTIONS_TABLE} in pyproject.toml."
        ),
        epilog=(
            f"exit codes: {EXIT_VALID} valid, {EXIT_INVALID} invalid title, "
            f"{EXIT_USAGE} usage error, {EXIT_CONFIG} config error"
        ),
        formatter_class=functools.partial(argparse.RawDescriptionHelpFormatter, width=_HELP_WIDTH),
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--title", metavar="TITLE", help="the title to validate")
    source.add_argument("--title-env", metavar="NAME", help="read the title from environment variable NAME")
    parser.add_argument(
        "--pyproject",
        type=Path,
        default=DEFAULT_PYPROJECT,
        metavar="PATH",
        help=f"path to pyproject.toml (default: {DEFAULT_PYPROJECT})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    title = args.title if args.title_env is None else os.environ.get(args.title_env)
    if title is None:
        print(f"error: environment variable {args.title_env} is not set", file=sys.stderr)
        return EXIT_USAGE
    try:
        rules = load_rules(args.pyproject)
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return EXIT_CONFIG
    verdict = validate(title, rules)
    if verdict.reason is None:
        lines = [f"valid: {title}", f"bump: {verdict.bump}"]
        print("\n".join(lines))
        return EXIT_VALID if report_to_github(lines) else EXIT_CONFIG
    lines = [verdict.reason, EXPECTED_LINE, f"allowed types: {', '.join(rules.allowed_types)}"]
    print("\n".join(lines), file=sys.stderr)
    report_to_github(lines, error=verdict.reason)
    return EXIT_INVALID


if __name__ == "__main__":
    sys.exit(main())
