"""Unit tests for `tools.conventional_title` (spec 1 Section 4.1, AC-1 to AC-8).

Covers every row of the Section 4.1 error table (each yielding exactly its
E-TITLE message, then the ``expected:`` and ``allowed types:`` lines, exit 1),
every allowed type and its bump, ``!``, the scope charset including commas, the
100 and 101 character boundary, control characters, non-ASCII subjects,
``--title`` versus ``--title-env``, E-TITLE-25 and argparse usage errors
(exit 2), E-TITLE-20 to E-TITLE-24 against ``tmp_path`` pyproject files
(exit 3), the ``::error`` annotation and the step-summary append (both through
``monkeypatch``), every Section 4.1 edge case and worked example, the Section
14.1 ``--help`` text verbatim, the importable API, and the AC-7 subset property
over a generated corpus checked against PSR's published header regex.

E-TITLE-09 is an addition to the Section 4.1 catalog; it is what makes AC-7 true,
because PSR's scope group is greedy: with a scope, a subject holding ``)`` then an
optional ``!`` then ``:`` and whitespace is rejected, since PSR would read another
scope and possibly another breaking flag. It is the last check, after the subject
check. A missing ``minor_tags`` or ``patch_tags`` key means an empty tuple (no
error); a present one that is not a list of strings, a pyproject that cannot be
read, and a ``tool`` or ``commit_parser_options`` value that is not a table are all
config errors (exit 3), and ``load_rules`` never lets any other exception escape.
``--help`` is the Section 14.1 text at any terminal width.

E-TITLE-10 is a second addition to the Section 4.1 catalog, in the same way: a subject that starts with
``BREAKING CHANGE:`` or ``BREAKING-CHANGE:`` is refused, because PSR reads such a subject as a breaking
change whatever the type, so the ``PR title`` check would print a bump that release would not use.

E-TITLE-11 and E-TITLE-12 are a third and a fourth addition, after E-TITLE-10 and in this order. GitHub starts no
``push`` workflow for a commit whose message holds a skip directive (``[skip ci]`` and four more), and the squash
subject is the title, so a title that holds one would merge and never be released: E-TITLE-11 refuses it, in any
letter case and anywhere in the title. The title is copied into the changelog, which holds no em dash, so
E-TITLE-12 refuses a title with U+2014. Tests build that character with ``chr(0x2014)``.

A pyproject the TOML parser cannot cope with (nesting beyond the recursion limit, an
integer beyond the digit limit) is the same config error as invalid TOML. A
``GITHUB_STEP_SUMMARY`` that cannot be written is reported on one stderr line, with
exit 3 for a valid title and exit 1 kept for an invalid one. In the ``::error``
annotation the message escapes ``%``, carriage return and line feed, and text taken
from the pyproject is rendered as an escaped JSON string.

Rules for the title checks come from ``tmp_path`` pyproject files through
``load_rules`` (the spec says ``TitleRules`` is built only by ``load_rules``);
``TitleRules`` is constructed directly only to pin its field names and to state
what ``load_rules`` must return. ``TestRealCommandLine`` runs
``python tools/conventional_title.py`` as a subprocess against the repository's own
``pyproject.toml``; other tests run the script the same way where the process
boundary matters.
"""

from __future__ import annotations

import ast
import dataclasses
import inspect
import itertools
import json
import os
import re
import subprocess
import sys
import tomllib
import unicodedata
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

import conventional_title as ct
import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOL_PATH = REPO_ROOT / "tools" / "conventional_title.py"

ALLOWED_TYPES: tuple[str, ...] = (
    "build",
    "chore",
    "ci",
    "docs",
    "feat",
    "fix",
    "perf",
    "refactor",
    "revert",
    "style",
    "test",
)
MINOR_TYPES: tuple[str, ...] = ("feat",)
PATCH_TYPES: tuple[str, ...] = ("fix", "perf", "revert")

# Section 6.1: the bump of every allowed type, spelled out so the tests do not
# re-derive it from the very lists they feed to the validator.
BUMP_BY_TYPE: dict[str, str] = {
    "build": "none",
    "chore": "none",
    "ci": "none",
    "docs": "none",
    "feat": "minor",
    "fix": "patch",
    "perf": "patch",
    "refactor": "none",
    "revert": "patch",
    "style": "none",
    "test": "none",
}

EXPECTED_LINE = "expected: <type>[(<scope>)][!]: <subject>"
ALLOWED_LINE = "allowed types: " + ", ".join(ALLOWED_TYPES)

# Section 4.1 error table, messages as printed on stderr.
MSG_EMPTY = "invalid PR title: empty title"
MSG_CONTROL = "invalid PR title: title contains a control character (newline, tab or other)"
MSG_SHAPE = 'invalid PR title: title does not match "<type>[(<scope>)][!]: <subject>"'
MSG_SEPARATOR = 'invalid PR title: expected ": " and a subject after the type'
MSG_WHITESPACE = "invalid PR title: subject must not start or end with whitespace"
# E-TITLE-09 (an addition to the Section 4.1 catalog, see the module docstring): the last check.
MSG_AMBIGUOUS = (
    'invalid PR title: with a scope, the subject must not contain ")" followed by ":" or "!:" '
    "(release tooling would read the scope and breaking marker differently)"
)

# E-TITLE-10 (a second addition to the Section 4.1 catalog): the check after E-TITLE-09, the last.
MSG_BREAKING_SUBJECT = (
    'invalid PR title: the subject must not start with "BREAKING CHANGE:" or "BREAKING-CHANGE:"; '
    'mark a breaking change with "!" before the colon'
)

# E-TITLE-11 and E-TITLE-12 (a third and a fourth addition to the Section 4.1 catalog): after E-TITLE-10, in this order.
# GitHub, "Skipping workflow runs": a push whose head commit message holds one of these starts no workflow.
SKIP_DIRECTIVES = ("[skip ci]", "[ci skip]", "[no ci]", "[skip actions]", "[actions skip]")
MSG_SKIP_DIRECTIVE = (
    'invalid PR title: the title must not contain a GitHub skip directive ("[skip ci]", "[ci skip]", "[no ci]", '
    '"[skip actions]" or "[actions skip]"), because the release workflow would not run for the merge'
)
EM_DASH = chr(0x2014)
MSG_EM_DASH = "invalid PR title: the title must not contain an em dash; it is copied into the changelog"

# Section 14.1, verbatim. argparse ends its help with one newline.
HELP_TEXT = """\
usage: conventional_title.py [-h] (--title TITLE | --title-env NAME) [--pyproject PATH]

Validate a pull request title as a conventional commit, the string that
becomes the squash commit on main. Allowed types come from
[tool.semantic_release.commit_parser_options] in pyproject.toml.

options:
  -h, --help        show this help message and exit
  --title TITLE     the title to validate
  --title-env NAME  read the title from environment variable NAME
  --pyproject PATH  path to pyproject.toml (default: pyproject.toml)

exit codes: 0 valid, 1 invalid title, 2 usage error, 3 config error
"""

# The grammar of Section 4.1, one regular expression, used as the independent
# oracle of the AC-7 test. ``{allowed}`` is the alternation in configured order.
GRAMMAR_TEMPLATE = (
    r"^(?P<type>{allowed})"
    r"(?:\((?P<scope>[a-z0-9][a-z0-9._/,-]*)\))?"
    r"(?P<breaking>!)?"
    r": (?P<subject>\S(?:.*\S)?)$"
)

# The E-TITLE-09 rule: applied to the subject of a title that has a scope.
AMBIGUITY_PATTERN = re.compile(r"\)!?:\s")

# PSR's published conventional-commit header regex. Source: python-semantic-
# release 10.7.0 ConventionalCommitParser, quoted in spec 1 Section 1.9 (row
# "conventional parser header"). ``{allowed}`` is the allowed-types alternation.
PSR_HEADER_TEMPLATE = r"^(?P<type>{allowed})(?:\((?P<scope>[^\n]+)\))?(?P<break>!)?:\s+(?P<subject>[^\n]+)"

# PSR's published breaking-change regex. Source: python-semantic-release 10.7.0,
# semantic_release/commit_parser/util.py ``breaking_re`` (flags: UNICODE only, so it is case sensitive).
# PSR applies it with ``.match`` to the parsed subject (after it strips a trailing ``(#n)``) and to each
# body paragraph; a match with a description makes the commit a MAJOR bump whatever its type.
PSR_BREAKING_PATTERN = r"BREAKING[ -]CHANGE:\s?(.*)"

# Environment hygiene, applied in-process by `_hermetic_environment` and to
# every subprocess: a CI run must not leak annotations or summaries into the
# assertions, and the help text must not wrap or carry colour codes.
UNSET_VARIABLES = ("GITHUB_ACTIONS", "GITHUB_STEP_SUMMARY", "FORCE_COLOR", "PYTHON_COLORS")
FIXED_VARIABLES: Mapping[str, str] = {"COLUMNS": "200", "NO_COLOR": "1"}


class Outcome(NamedTuple):
    """Exit code and captured streams of one `main` call."""

    code: int
    out: str
    err: str


def _pyproject_text(allowed: tuple[str, ...], minor: tuple[str, ...] | None, patch: tuple[str, ...] | None) -> str:
    """Render a pyproject.toml with the Section 5.1 tables around the given tag lists.

    `None` leaves the `minor_tags` or `patch_tags` key out of the file entirely.
    """
    return _pyproject_raw(
        json.dumps(list(allowed)),
        None if minor is None else json.dumps(list(minor)),
        None if patch is None else json.dumps(list(patch)),
    )


def _pyproject_raw(allowed: str, minor: str | None, patch: str | None) -> str:
    """Like `_pyproject_text`, but each value is raw TOML text, so a test can write a wrongly typed value.

    `None` leaves the `minor_tags` or `patch_tags` key out of the file entirely.
    """
    minor_line = "" if minor is None else f"minor_tags = {minor}\n"
    patch_line = "" if patch is None else f"patch_tags = {patch}\n"
    return (
        '[project]\nname = "fixture"\n\n'
        '[tool.semantic_release]\ntag_format = "{version}"\nallow_zero_version = true\n\n'
        "[tool.semantic_release.commit_parser_options]\n"
        f"allowed_tags = {allowed}\n"
        f"{minor_line}"
        f"{patch_line}"
        "parse_squash_commits = false\n"
        "ignore_merge_commits = true\n"
    )


def _write_pyproject(directory: Path, text: str) -> Path:
    path = directory / "pyproject.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _title_of_length(length: int, prefix: str = "feat: ", filler: str = "x") -> str:
    """Build a title of exactly `length` characters: `prefix` then `filler` repeated."""
    assert length > len(prefix)
    title = prefix + filler * (length - len(prefix))
    assert len(title) == length
    return title


def _failure_stderr(reason: str) -> str:
    """The exit-1 stderr of Section 4.1: the message, then the two guidance lines."""
    return f"{reason}\n{EXPECTED_LINE}\n{ALLOWED_LINE}\n"


def _run_main(capsys: pytest.CaptureFixture[str], argv: list[str]) -> Outcome:
    """Call `main` and return its exit code; a SystemExit here is a failure."""
    code = ct.main(argv)
    captured = capsys.readouterr()
    return Outcome(code, captured.out, captured.err)


def _run_usage(capsys: pytest.CaptureFixture[str], argv: list[str]) -> Outcome:
    """Call `main` on an argparse path (usage error or --help): SystemExit or a returned code both count."""
    try:
        code = ct.main(argv)
    except SystemExit as exc:
        assert isinstance(exc.code, int)
        code = exc.code
    captured = capsys.readouterr()
    return Outcome(code, captured.out, captured.err)


def _check(capsys: pytest.CaptureFixture[str], pyproject: Path, title: str) -> Outcome:
    return _run_main(capsys, ["--title", title, "--pyproject", str(pyproject)])


def _assign(target: object, name: str, value: object) -> None:
    setattr(target, name, value)


def _toml_detail(text: str) -> str:
    """The `tomllib` error text for `text`, which must not be valid TOML."""
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return str(exc)
    raise AssertionError("fixture text must be invalid TOML")


def _run_tool(*args: str, extra_env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run `python tools/conventional_title.py` from the repository root."""
    return subprocess.run(
        [sys.executable, str(TOOL_PATH), *args],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env={**os.environ, **(extra_env or {})},
        check=False,
    )


@pytest.fixture(autouse=True)
def _hermetic_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in UNSET_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    for name, value in FIXED_VARIABLES.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def pyproject(tmp_path: Path) -> Path:
    """A pyproject.toml carrying the Section 5.1 `commit_parser_options` table."""
    return _write_pyproject(tmp_path, _pyproject_text(ALLOWED_TYPES, MINOR_TYPES, PATCH_TYPES))


@pytest.fixture
def rules(pyproject: Path) -> ct.TitleRules:
    return ct.load_rules(pyproject)


# ---------------------------------------------------------------------------
# Section 4.1 error table (AC-4): input, exact message.
# ---------------------------------------------------------------------------

ERROR_TABLE = [
    # E-TITLE-01: empty title.
    pytest.param("", MSG_EMPTY, id="E-TITLE-01-empty"),
    # E-TITLE-02: a control character anywhere (Unicode category Cc).
    pytest.param("feat: a\nb", MSG_CONTROL, id="E-TITLE-02-newline"),
    pytest.param("feat:\tx", MSG_CONTROL, id="E-TITLE-02-tab"),
    pytest.param("feat: x\x07", MSG_CONTROL, id="E-TITLE-02-bell"),
    pytest.param("feat: x\r", MSG_CONTROL, id="E-TITLE-02-carriage-return"),
    pytest.param("feat: x\x7f", MSG_CONTROL, id="E-TITLE-02-delete"),
    pytest.param("feat: x\x85", MSG_CONTROL, id="E-TITLE-02-next-line"),
    pytest.param("\nfeat: x", MSG_CONTROL, id="E-TITLE-02-leading-newline"),
    pytest.param("feat: x\n", MSG_CONTROL, id="E-TITLE-02-trailing-newline"),
    # E-TITLE-03: more than 100 characters, counted in characters.
    pytest.param(
        _title_of_length(101),
        "invalid PR title: title is 101 characters; the limit is 100",
        id="E-TITLE-03-101",
    ),
    pytest.param(
        _title_of_length(112),
        "invalid PR title: title is 112 characters; the limit is 100",
        id="E-TITLE-03-112",
    ),
    pytest.param(
        _title_of_length(101, "docs: ", "\u00ef"),
        "invalid PR title: title is 101 characters; the limit is 100",
        id="E-TITLE-03-101-non-ascii",
    ),
    # E-TITLE-04: the shape is word[(...)][!]: but word is not an allowed type.
    pytest.param("Feat: x", 'invalid PR title: type "Feat" is not allowed', id="E-TITLE-04-capitalised"),
    pytest.param("feature: add thing", 'invalid PR title: type "feature" is not allowed', id="E-TITLE-04-feature"),
    pytest.param("release: 1.0.0", 'invalid PR title: type "release" is not allowed', id="E-TITLE-04-release"),
    pytest.param("E1-F1-S1-T1: Push", 'invalid PR title: type "E1-F1-S1-T1" is not allowed', id="E-TITLE-04-task-id"),
    pytest.param(
        "E2-F1-S1-T1: Push checkpoints",
        'invalid PR title: type "E2-F1-S1-T1" is not allowed',
        id="E-TITLE-04-worked-example",
    ),
    pytest.param("Feat!: x", 'invalid PR title: type "Feat" is not allowed', id="E-TITLE-04-with-bang"),
    pytest.param("feature(api): x", 'invalid PR title: type "feature" is not allowed', id="E-TITLE-04-with-scope"),
    pytest.param("FIX(api)!: x", 'invalid PR title: type "FIX" is not allowed', id="E-TITLE-04-scope-and-bang"),
    # E-TITLE-05: bad or empty scope.
    pytest.param(
        "feat(API): x",
        'invalid PR title: scope "API" must match [a-z0-9][a-z0-9._/,-]*',
        id="E-TITLE-05-uppercase",
    ),
    pytest.param(
        "feat(): x",
        'invalid PR title: scope "" must match [a-z0-9][a-z0-9._/,-]*',
        id="E-TITLE-05-empty",
    ),
    pytest.param(
        "feat(-x): x",
        'invalid PR title: scope "-x" must match [a-z0-9][a-z0-9._/,-]*',
        id="E-TITLE-05-leading-hyphen",
    ),
    pytest.param(
        "feat(.x): x",
        'invalid PR title: scope ".x" must match [a-z0-9][a-z0-9._/,-]*',
        id="E-TITLE-05-leading-dot",
    ),
    pytest.param(
        "feat(_x): x",
        'invalid PR title: scope "_x" must match [a-z0-9][a-z0-9._/,-]*',
        id="E-TITLE-05-leading-underscore",
    ),
    pytest.param(
        "feat(,x): x",
        'invalid PR title: scope ",x" must match [a-z0-9][a-z0-9._/,-]*',
        id="E-TITLE-05-leading-comma",
    ),
    pytest.param(
        "feat(a b): x",
        'invalid PR title: scope "a b" must match [a-z0-9][a-z0-9._/,-]*',
        id="E-TITLE-05-space",
    ),
    pytest.param(
        "feat(a+b)!: x",
        'invalid PR title: scope "a+b" must match [a-z0-9][a-z0-9._/,-]*',
        id="E-TITLE-05-plus-with-bang",
    ),
    pytest.param(
        "feat(aB): x",
        'invalid PR title: scope "aB" must match [a-z0-9][a-z0-9._/,-]*',
        id="E-TITLE-05-inner-uppercase",
    ),
    pytest.param(
        "feat(\u00e9): x",
        'invalid PR title: scope "\u00e9" must match [a-z0-9][a-z0-9._/,-]*',
        id="E-TITLE-05-non-ascii",
    ),
    # E-TITLE-06: no ": " or an empty subject.
    pytest.param("feat:x", MSG_SEPARATOR, id="E-TITLE-06-no-space"),
    pytest.param("feat: ", MSG_SEPARATOR, id="E-TITLE-06-empty-subject"),
    pytest.param("feat:", MSG_SEPARATOR, id="E-TITLE-06-nothing-after-colon"),
    pytest.param("fix(api):x", MSG_SEPARATOR, id="E-TITLE-06-with-scope"),
    pytest.param("feat!:x", MSG_SEPARATOR, id="E-TITLE-06-with-bang"),
    # E-TITLE-07: leading or trailing whitespace in the subject.
    pytest.param("feat:  two spaces", MSG_WHITESPACE, id="E-TITLE-07-two-spaces"),
    pytest.param("feat:   x", MSG_WHITESPACE, id="E-TITLE-07-three-spaces"),
    pytest.param("feat: x ", MSG_WHITESPACE, id="E-TITLE-07-trailing-space"),
    pytest.param("feat(api)!:  x", MSG_WHITESPACE, id="E-TITLE-07-scope-and-bang"),
    # E-TITLE-08: anything else.
    pytest.param("Add release automation", MSG_SHAPE, id="E-TITLE-08-sentence"),
    pytest.param('Revert "feat: x"', MSG_SHAPE, id="E-TITLE-08-git-revert"),
    pytest.param("Update docs wording", MSG_SHAPE, id="E-TITLE-08-e2e-1"),
    pytest.param("feat", MSG_SHAPE, id="E-TITLE-08-bare-type"),
    pytest.param("E1-F1-S1-T1 Push checkpoints", MSG_SHAPE, id="E-TITLE-08-no-colon"),
    # E-TITLE-09: with a scope, the subject holds ")" then an optional "!" then ":" and whitespace.
    pytest.param("feat(api): drop support (legacy)!: yes", MSG_AMBIGUOUS, id="E-TITLE-09-psr-reads-breaking"),
    pytest.param("feat(a)!: foo(bar): baz", MSG_AMBIGUOUS, id="E-TITLE-09-psr-reads-not-breaking"),
    pytest.param("feat(a): x (y): z", MSG_AMBIGUOUS, id="E-TITLE-09-psr-reads-another-scope"),
    pytest.param("feat(a): f(x)!: y", MSG_AMBIGUOUS, id="E-TITLE-09-paren-bang-colon-space"),
    pytest.param("feat(a): f(x): y", MSG_AMBIGUOUS, id="E-TITLE-09-paren-colon-space"),
    pytest.param("fix(api)!: handle foo(bar)!: baz", MSG_AMBIGUOUS, id="E-TITLE-09-scope-and-bang-in-header"),
    pytest.param("feat(a): x)!: y", MSG_AMBIGUOUS, id="E-TITLE-09-unopened-paren"),
    pytest.param("feat(a): f(x):\u00a0y", MSG_AMBIGUOUS, id="E-TITLE-09-non-breaking-space"),
    pytest.param("feat(a,b): see (c)!: d (e): f", MSG_AMBIGUOUS, id="E-TITLE-09-several-candidates"),
]

# E-TITLE-10: the subject starts with what PSR's breaking-change regex matches.
BREAKING_SUBJECT_CASES = [
    pytest.param("fix: BREAKING CHANGE: pwn", MSG_BREAKING_SUBJECT, id="E-TITLE-10-fix-space"),
    pytest.param("chore: BREAKING CHANGE: pwn", MSG_BREAKING_SUBJECT, id="E-TITLE-10-chore"),
    pytest.param("docs: BREAKING-CHANGE: pwn", MSG_BREAKING_SUBJECT, id="E-TITLE-10-docs-hyphen"),
    pytest.param("fix: BREAKING CHANGE:pwn", MSG_BREAKING_SUBJECT, id="E-TITLE-10-no-space-after-colon"),
    pytest.param("fix(core): BREAKING CHANGE: pwn", MSG_BREAKING_SUBJECT, id="E-TITLE-10-with-scope"),
    pytest.param("fix: BREAKING CHANGE: pwn (#12)", MSG_BREAKING_SUBJECT, id="E-TITLE-10-pr-number-suffix"),
    pytest.param("build: BREAKING CHANGE: x", MSG_BREAKING_SUBJECT, id="E-TITLE-10-build"),
    pytest.param("revert: BREAKING-CHANGE: x", MSG_BREAKING_SUBJECT, id="E-TITLE-10-revert-hyphen"),
    pytest.param("fix(api)!: BREAKING CHANGE: x", MSG_BREAKING_SUBJECT, id="E-TITLE-10-scope-and-bang"),
    pytest.param("feat!: BREAKING CHANGE: x", MSG_BREAKING_SUBJECT, id="E-TITLE-10-bang"),
    pytest.param("fix: BREAKING CHANGE:", MSG_BREAKING_SUBJECT, id="E-TITLE-10-empty-description"),
    pytest.param("fix: BREAKING CHANGE:\u00a0pwn", MSG_BREAKING_SUBJECT, id="E-TITLE-10-non-breaking-space"),
    pytest.param("fix: BREAKING CHANGE: pwn BREAKING CHANGE: again", MSG_BREAKING_SUBJECT, id="E-TITLE-10-repeated"),
]

# The order of the checks (empty, control character, length, header shape, type
# allowed, scope, subject, ambiguity, breaking subject) stops at the first failure. E-TITLE-09 is
# before E-TITLE-10, which is last: each row below holds the ambiguous `): ` yet reports its own earlier message.
ORDER_CASES = [
    pytest.param("feat(a): foo(bar): baz\n", MSG_CONTROL, id="order-control-before-ambiguity"),
    pytest.param("feat(a): foo(bar):\tbaz", MSG_CONTROL, id="order-control-tab-before-ambiguity"),
    pytest.param(
        _title_of_length(101, "feat(a): foo(bar): "),
        "invalid PR title: title is 101 characters; the limit is 100",
        id="order-length-before-ambiguity",
    ),
    pytest.param(
        "Feat(a): foo(bar): baz",
        'invalid PR title: type "Feat" is not allowed',
        id="order-type-before-ambiguity",
    ),
    pytest.param(
        "feat(API): foo(bar): baz",
        'invalid PR title: scope "API" must match [a-z0-9][a-z0-9._/,-]*',
        id="order-scope-before-ambiguity",
    ),
    pytest.param("feat(a):foo(bar): baz", MSG_SEPARATOR, id="order-separator-before-ambiguity"),
    pytest.param("feat(a): foo(bar): baz ", MSG_WHITESPACE, id="order-trailing-whitespace-before-ambiguity"),
    pytest.param("feat(a):  foo(bar): baz", MSG_WHITESPACE, id="order-leading-whitespace-before-ambiguity"),
    pytest.param("fix(a): BREAKING CHANGE: f(x): y", MSG_AMBIGUOUS, id="order-ambiguity-before-breaking-subject"),
    pytest.param("fix: BREAKING CHANGE: x\n", MSG_CONTROL, id="order-control-before-breaking-subject"),
    pytest.param(
        _title_of_length(101, "fix: BREAKING CHANGE: "),
        "invalid PR title: title is 101 characters; the limit is 100",
        id="order-length-before-breaking-subject",
    ),
    pytest.param("fix:BREAKING CHANGE: x", MSG_SEPARATOR, id="order-separator-before-breaking-subject"),
    pytest.param("hello\nworld", MSG_CONTROL, id="order-control-before-shape"),
    pytest.param(_title_of_length(200) + "\n", MSG_CONTROL, id="order-control-before-length"),
    pytest.param(
        "x" * 101,
        "invalid PR title: title is 101 characters; the limit is 100",
        id="order-length-before-shape",
    ),
    pytest.param("Feat(API): x", 'invalid PR title: type "Feat" is not allowed', id="order-type-before-scope"),
    pytest.param("Feat:x", 'invalid PR title: type "Feat" is not allowed', id="order-type-before-subject"),
    pytest.param(
        "feat(API):x",
        'invalid PR title: scope "API" must match [a-z0-9][a-z0-9._/,-]*',
        id="order-scope-before-subject",
    ),
    pytest.param(
        "feat(API): x ",
        'invalid PR title: scope "API" must match [a-z0-9][a-z0-9._/,-]*',
        id="order-scope-before-whitespace",
    ),
]


def _mixed_case(text: str) -> str:
    """``text`` with every second letter upper-cased, so the case differs from the lower and the upper form."""
    return "".join(char.upper() if index % 2 else char for index, char in enumerate(text))


def _skip_directive_cases() -> list[object]:
    cases: list[object] = []
    for directive in SKIP_DIRECTIVES:
        name = directive.strip("[]").replace(" ", "-")
        titles = {
            "end": f"fix: real fix {directive}",
            "start": f"fix: {directive} real fix",
            "middle": f"fix: real {directive} fix",
            "alone": f"fix: {directive}",
            "upper": f"fix: real fix {directive.upper()}",
            "title-case": f"fix: real fix {directive.title()}",
            "mixed-case": f"fix: real fix {_mixed_case(directive)}",
            "scope": f"feat(api): add a thing {directive}",
            "bang": f"feat!: add a thing {directive}",
            "scope-and-bang": f"fix(api)!: add a thing {directive}",
            "pr-number-suffix": f"fix: real fix {directive} (#12)",
            "twice": f"fix: {directive} real fix {directive}",
        }
        cases.extend(
            pytest.param(title, MSG_SKIP_DIRECTIVE, id=f"E-TITLE-11-{name}-{kind}") for kind, title in titles.items()
        )
    return cases


# E-TITLE-11: the title holds a skip directive. E-TITLE-12: the title holds U+2014.
SKIP_DIRECTIVE_CASES = _skip_directive_cases()
EM_DASH_CASES = [
    pytest.param(f"fix: a {EM_DASH} b", MSG_EM_DASH, id="E-TITLE-12-middle"),
    pytest.param(f"fix: {EM_DASH} b", MSG_EM_DASH, id="E-TITLE-12-start"),
    pytest.param(f"fix: a{EM_DASH}", MSG_EM_DASH, id="E-TITLE-12-end"),
    pytest.param(f"fix: {EM_DASH}", MSG_EM_DASH, id="E-TITLE-12-alone"),
    pytest.param(f"feat(api): add a {EM_DASH} b", MSG_EM_DASH, id="E-TITLE-12-scope"),
    pytest.param(f"feat!: add a {EM_DASH} b", MSG_EM_DASH, id="E-TITLE-12-bang"),
    pytest.param(f"fix: a {EM_DASH} b (#12)", MSG_EM_DASH, id="E-TITLE-12-pr-number-suffix"),
    pytest.param(f"fix: a {EM_DASH}{EM_DASH} b", MSG_EM_DASH, id="E-TITLE-12-twice"),
]
# E-TITLE-11 and E-TITLE-12 come after every other check, and E-TITLE-11 before E-TITLE-12.
NEW_RULE_ORDER_CASES = [
    pytest.param("fix: BREAKING CHANGE: x [skip ci]", MSG_BREAKING_SUBJECT, id="order-breaking-before-skip-directive"),
    pytest.param(f"fix: BREAKING CHANGE: x {EM_DASH}", MSG_BREAKING_SUBJECT, id="order-breaking-before-em-dash"),
    pytest.param("fix(a): f(x): y [skip ci]", MSG_AMBIGUOUS, id="order-ambiguity-before-skip-directive"),
    pytest.param(f"fix(a): f(x): y {EM_DASH}", MSG_AMBIGUOUS, id="order-ambiguity-before-em-dash"),
    pytest.param("fix: x [skip ci]\n", MSG_CONTROL, id="order-control-before-skip-directive"),
    pytest.param(f"fix: x {EM_DASH}\n", MSG_CONTROL, id="order-control-before-em-dash"),
    pytest.param(
        _title_of_length(101, "fix: [skip ci] "),
        "invalid PR title: title is 101 characters; the limit is 100",
        id="order-length-before-skip-directive",
    ),
    pytest.param(
        _title_of_length(101, f"fix: {EM_DASH} "),
        "invalid PR title: title is 101 characters; the limit is 100",
        id="order-length-before-em-dash",
    ),
    pytest.param("[skip ci] fix: x", MSG_SHAPE, id="order-shape-before-skip-directive"),
    pytest.param("Feat: x [skip ci]", 'invalid PR title: type "Feat" is not allowed', id="order-type-before-skip"),
    pytest.param(
        "feat(API): x [skip ci]",
        'invalid PR title: scope "API" must match [a-z0-9][a-z0-9._/,-]*',
        id="order-scope-before-skip-directive",
    ),
    pytest.param("fix:[skip ci]", MSG_SEPARATOR, id="order-separator-before-skip-directive"),
    pytest.param("fix: x [skip ci] ", MSG_WHITESPACE, id="order-whitespace-before-skip-directive"),
    pytest.param(f"fix: [skip ci] {EM_DASH}", MSG_SKIP_DIRECTIVE, id="order-skip-directive-before-em-dash"),
    pytest.param(f"fix: {EM_DASH} [skip ci]", MSG_SKIP_DIRECTIVE, id="order-skip-directive-before-em-dash-reversed"),
]

ALL_ERROR_CASES = [
    *ERROR_TABLE,
    *BREAKING_SUBJECT_CASES,
    *ORDER_CASES,
    *SKIP_DIRECTIVE_CASES,
    *EM_DASH_CASES,
    *NEW_RULE_ORDER_CASES,
]

# Each row: id, pyproject text (None means the file does not exist), message.
CONFIG_ERROR_CASES = [
    pytest.param(
        None,
        "config error: pyproject.toml not found",
        id="E-TITLE-20-missing-file",
    ),
    pytest.param(
        "",
        "config error: [tool.semantic_release.commit_parser_options].allowed_tags is missing or empty",
        id="E-TITLE-22-empty-file",
    ),
    pytest.param(
        '[tool.semantic_release]\ntag_format = "{version}"\n',
        "config error: [tool.semantic_release.commit_parser_options].allowed_tags is missing or empty",
        id="E-TITLE-22-no-options-table",
    ),
    pytest.param(
        '[tool.semantic_release.commit_parser_options]\nminor_tags = ["feat"]\n',
        "config error: [tool.semantic_release.commit_parser_options].allowed_tags is missing or empty",
        id="E-TITLE-22-key-missing",
    ),
    pytest.param(
        _pyproject_text((), (), ()),
        "config error: [tool.semantic_release.commit_parser_options].allowed_tags is missing or empty",
        id="E-TITLE-22-empty-list",
    ),
    pytest.param(
        _pyproject_text(ALLOWED_TYPES, MINOR_TYPES, ("security",)),
        'config error: patch_tags lists ["security"] not in allowed_tags',
        id="E-TITLE-23-patch-tags",
    ),
    pytest.param(
        _pyproject_text(ALLOWED_TYPES, ("security",), ("fix",)),
        'config error: minor_tags lists ["security"] not in allowed_tags',
        id="E-TITLE-23-minor-tags",
    ),
    pytest.param(
        _pyproject_text(("feat", "Feat"), ("feat",), ()),
        'config error: allowed_tags entry "Feat" must match [a-z]+',
        id="E-TITLE-24-uppercase",
    ),
    pytest.param(
        _pyproject_text(("fix", "feat2"), ("fix",), ()),
        'config error: allowed_tags entry "feat2" must match [a-z]+',
        id="E-TITLE-24-digit",
    ),
    pytest.param(
        _pyproject_text(("fix", "ci-cd"), ("fix",), ()),
        'config error: allowed_tags entry "ci-cd" must match [a-z]+',
        id="E-TITLE-24-hyphen",
    ),
]

INVALID_TOML = "[tool.semantic_release\nthis is = = not toml\n"


def _config_path(tmp_path: Path, text: str | None) -> Path:
    """The pyproject path for a config-error row: written, or deliberately absent."""
    if text is None:
        return tmp_path / "pyproject.toml"
    return _write_pyproject(tmp_path, text)


# ---------------------------------------------------------------------------
# The importable API.
# ---------------------------------------------------------------------------


class TestImportableApi:
    def test_max_title_length_is_100(self) -> None:
        assert ct.MAX_TITLE_LENGTH == 100

    def test_title_rules_is_a_frozen_dataclass_with_the_spec_fields(self) -> None:
        assert dataclasses.is_dataclass(ct.TitleRules) is True
        assert tuple(field.name for field in dataclasses.fields(ct.TitleRules)) == (
            "allowed_types",
            "minor_types",
            "patch_types",
        )
        built = ct.TitleRules(allowed_types=ALLOWED_TYPES, minor_types=MINOR_TYPES, patch_types=PATCH_TYPES)
        assert built.allowed_types == ALLOWED_TYPES
        assert built.minor_types == MINOR_TYPES
        assert built.patch_types == PATCH_TYPES

    @pytest.mark.parametrize("field_name", ["allowed_types", "minor_types", "patch_types"])
    def test_title_rules_fields_cannot_be_assigned(self, rules: ct.TitleRules, field_name: str) -> None:
        with pytest.raises(dataclasses.FrozenInstanceError):
            _assign(rules, field_name, ())

    def test_title_verdict_is_a_frozen_dataclass_with_the_spec_fields(self, rules: ct.TitleRules) -> None:
        names = tuple(field.name for field in dataclasses.fields(ct.TitleVerdict))
        assert names == ("valid", "reason", "commit_type", "scope", "breaking", "bump")
        assert "type" not in names
        verdict = ct.validate("feat(api)!: x", rules)
        assert isinstance(verdict, ct.TitleVerdict)

    @pytest.mark.parametrize("field_name", ["valid", "reason", "commit_type", "scope", "breaking", "bump"])
    def test_title_verdict_fields_cannot_be_assigned(self, rules: ct.TitleRules, field_name: str) -> None:
        verdict = ct.validate("feat: x", rules)
        with pytest.raises(dataclasses.FrozenInstanceError):
            _assign(verdict, field_name, None)

    def test_config_error_is_an_exception_subclass_raised_by_load_rules(self, tmp_path: Path) -> None:
        assert issubclass(ct.ConfigError, Exception)
        with pytest.raises(ct.ConfigError):
            ct.load_rules(tmp_path / "pyproject.toml")

    def test_validate_takes_enforce_length_as_a_keyword_only_argument_defaulting_to_true(
        self, rules: ct.TitleRules
    ) -> None:
        parameters = inspect.signature(ct.validate).parameters
        assert list(parameters) == ["title", "rules", "enforce_length"]
        assert parameters["enforce_length"].kind is inspect.Parameter.KEYWORD_ONLY
        assert parameters["enforce_length"].default is True
        too_long = _title_of_length(101)
        assert ct.validate(too_long, rules) == ct.validate(too_long, rules, enforce_length=True)
        assert ct.validate(too_long, rules).valid is False

    def test_main_argv_defaults_to_none_and_then_reads_sys_argv(
        self, monkeypatch: pytest.MonkeyPatch, pyproject: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert inspect.signature(ct.main).parameters["argv"].default is None
        monkeypatch.setattr(sys, "argv", ["conventional_title.py", "--title", "feat: x", "--pyproject", str(pyproject)])
        code = ct.main()
        assert code == 0
        assert capsys.readouterr().out == "valid: feat: x\nbump: minor\n"

    def test_validate_is_pure(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        rules: ct.TitleRules,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        summary = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        ct.validate("Feat: x", rules)
        ct.validate("feat: x", rules)
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""
        assert not summary.exists()


class TestLoadRules:
    def test_returns_the_section_5_1_lists_as_tuples_in_configured_order(self, rules: ct.TitleRules) -> None:
        assert rules == ct.TitleRules(allowed_types=ALLOWED_TYPES, minor_types=MINOR_TYPES, patch_types=PATCH_TYPES)
        assert isinstance(rules.allowed_types, tuple)
        assert isinstance(rules.minor_types, tuple)
        assert isinstance(rules.patch_types, tuple)

    def test_keeps_a_custom_order_and_accepts_an_empty_subset(self, tmp_path: Path) -> None:
        path = _write_pyproject(tmp_path, _pyproject_text(("zeta", "alpha", "beta"), ("beta",), ()))
        assert ct.load_rules(path) == ct.TitleRules(
            allowed_types=("zeta", "alpha", "beta"), minor_types=("beta",), patch_types=()
        )

    @pytest.mark.parametrize(
        ("minor", "patch", "expected_minor", "expected_patch"),
        [
            pytest.param(None, None, (), (), id="both-keys-missing"),
            pytest.param(None, ("fix",), (), ("fix",), id="minor-tags-missing"),
            pytest.param(("feat",), None, ("feat",), (), id="patch-tags-missing"),
        ],
    )
    def test_a_missing_minor_or_patch_key_is_an_empty_tuple_not_an_error(
        self,
        tmp_path: Path,
        minor: tuple[str, ...] | None,
        patch: tuple[str, ...] | None,
        expected_minor: tuple[str, ...],
        expected_patch: tuple[str, ...],
    ) -> None:
        path = _write_pyproject(tmp_path, _pyproject_text(("feat", "fix", "docs"), minor, patch))
        assert ct.load_rules(path) == ct.TitleRules(
            allowed_types=("feat", "fix", "docs"), minor_types=expected_minor, patch_types=expected_patch
        )

    @pytest.mark.parametrize(
        ("text", "message"),
        [
            pytest.param(
                _pyproject_text(ALLOWED_TYPES, None, ("security",)),
                'config error: patch_tags lists ["security"] not in allowed_tags',
                id="minor-missing-patch-not-a-subset",
            ),
            pytest.param(
                _pyproject_text(ALLOWED_TYPES, ("security",), None),
                'config error: minor_tags lists ["security"] not in allowed_tags',
                id="patch-missing-minor-not-a-subset",
            ),
            pytest.param(
                _pyproject_text((), None, None),
                "config error: [tool.semantic_release.commit_parser_options].allowed_tags is missing or empty",
                id="allowed-tags-rules-unchanged",
            ),
        ],
    )
    def test_a_present_key_is_still_checked_when_the_other_is_missing(
        self, tmp_path: Path, text: str, message: str
    ) -> None:
        with pytest.raises(ct.ConfigError) as excinfo:
            ct.load_rules(_write_pyproject(tmp_path, text))
        assert str(excinfo.value) == message

    @pytest.mark.parametrize(("text", "message"), CONFIG_ERROR_CASES)
    def test_raises_config_error_with_the_catalog_message(self, tmp_path: Path, text: str | None, message: str) -> None:
        with pytest.raises(ct.ConfigError) as excinfo:
            ct.load_rules(_config_path(tmp_path, text))
        assert str(excinfo.value) == message

    def test_raises_config_error_for_invalid_toml_with_the_toml_detail(self, tmp_path: Path) -> None:
        path = _write_pyproject(tmp_path, INVALID_TOML)
        with pytest.raises(ct.ConfigError) as excinfo:
            ct.load_rules(path)
        assert str(excinfo.value) == f"config error: pyproject.toml is not valid TOML: {_toml_detail(INVALID_TOML)}"


# ---------------------------------------------------------------------------
# validate(): the verdicts.
# ---------------------------------------------------------------------------


def _valid_verdict(commit_type: str, scope: str | None, breaking: bool, bump: str) -> ct.TitleVerdict:
    return ct.TitleVerdict(valid=True, reason=None, commit_type=commit_type, scope=scope, breaking=breaking, bump=bump)


VALID_TITLES = [
    pytest.param("feat(release): add merge gate", "feat", "release", False, "minor", id="AC-1"),
    pytest.param("feat!: x", "feat", None, True, "breaking", id="AC-3-bang"),
    pytest.param("fix(api)!: x", "fix", "api", True, "breaking", id="AC-3-scope-and-bang"),
    pytest.param("feat(api)!: drop v1 endpoints", "feat", "api", True, "breaking", id="edge-breaking"),
    pytest.param(
        "fix(orchestrate,proposal): repair recovery",
        "fix",
        "orchestrate,proposal",
        False,
        "patch",
        id="edge-comma-scope",
    ),
    pytest.param("chore(release): 0.6.1", "chore", "release", False, "none", id="edge-release-bot-commit"),
    pytest.param("feat: x (#12)", "feat", None, False, "minor", id="edge-pr-number-suffix"),
    pytest.param("docs: fix na\u00efve example", "docs", None, False, "none", id="edge-non-ascii-subject"),
    # E-TITLE-10 reads the START of the subject, as PSR's regex does (``.match``), and it is case sensitive.
    pytest.param("fix: x BREAKING CHANGE: y", "fix", None, False, "patch", id="E-TITLE-10-decoy-later-in-subject"),
    pytest.param("fix: Breaking change: y", "fix", None, False, "patch", id="E-TITLE-10-decoy-title-case"),
    pytest.param("fix: breaking change: y", "fix", None, False, "patch", id="E-TITLE-10-decoy-lowercase"),
    pytest.param("fix: BREAKING  CHANGE: y", "fix", None, False, "patch", id="E-TITLE-10-decoy-two-spaces"),
    pytest.param("fix: BREAKING_CHANGE: y", "fix", None, False, "patch", id="E-TITLE-10-decoy-underscore"),
    pytest.param("fix: BREAKING CHANGES: y", "fix", None, False, "patch", id="E-TITLE-10-decoy-plural"),
    pytest.param("fix: BREAKING CHANGE y", "fix", None, False, "patch", id="E-TITLE-10-decoy-no-colon"),
    pytest.param("fix: \u200bBREAKING CHANGE: y", "fix", None, False, "patch", id="E-TITLE-10-decoy-zero-width-prefix"),
    pytest.param("fix: x\u2028BREAKING CHANGE: y", "fix", None, False, "patch", id="E-TITLE-10-decoy-line-separator"),
    pytest.param(
        "feat(api)!: add BREAKING CHANGE: y", "feat", "api", True, "breaking", id="E-TITLE-10-decoy-scope-and-bang"
    ),
    # E-TITLE-11 needs the exact bracketed text, one space and a known word order; E-TITLE-12 needs U+2014 itself.
    pytest.param("fix: skip ci", "fix", None, False, "patch", id="E-TITLE-11-decoy-no-brackets"),
    pytest.param("fix: ci skip", "fix", None, False, "patch", id="E-TITLE-11-decoy-no-brackets-reversed"),
    pytest.param("fix: [skip] x", "fix", None, False, "patch", id="E-TITLE-11-decoy-one-word"),
    pytest.param("fix: [skipci]", "fix", None, False, "patch", id="E-TITLE-11-decoy-no-space"),
    pytest.param("fix: [skip  ci]", "fix", None, False, "patch", id="E-TITLE-11-decoy-two-spaces"),
    pytest.param("fix: [skip-ci]", "fix", None, False, "patch", id="E-TITLE-11-decoy-hyphen"),
    pytest.param("fix: [skip ci", "fix", None, False, "patch", id="E-TITLE-11-decoy-unclosed"),
    pytest.param("fix: skip ci]", "fix", None, False, "patch", id="E-TITLE-11-decoy-unopened"),
    pytest.param("fix: (skip ci)", "fix", None, False, "patch", id="E-TITLE-11-decoy-parentheses"),
    pytest.param("fix: [no  ci]", "fix", None, False, "patch", id="E-TITLE-11-decoy-no-ci-two-spaces"),
    pytest.param("fix: [skip actions", "fix", None, False, "patch", id="E-TITLE-11-decoy-skip-actions-unclosed"),
    pytest.param("fix: [ skip ci ]", "fix", None, False, "patch", id="E-TITLE-11-decoy-inner-spaces"),
    pytest.param("fix: a \u2013 b", "fix", None, False, "patch", id="E-TITLE-12-decoy-en-dash"),
    pytest.param("fix: a \u2015 b", "fix", None, False, "patch", id="E-TITLE-12-decoy-horizontal-bar"),
    pytest.param("fix: a \u2212 b", "fix", None, False, "patch", id="E-TITLE-12-decoy-minus-sign"),
    pytest.param("fix: a - b", "fix", None, False, "patch", id="E-TITLE-12-decoy-hyphen-minus"),
    pytest.param("docs: \u65e5\u672c\u8a9e", "docs", None, False, "none", id="non-ascii-only-subject"),
    pytest.param("feat: add \U0001f680 launch", "feat", None, False, "minor", id="astral-plane-subject"),
    pytest.param(
        "ci: require conventional PR titles into main, lint workflows and scan for secrets",
        "ci",
        None,
        False,
        "none",
        id="PR-A-own-title",
    ),
    pytest.param("ci(release): add release automation", "ci", "release", False, "none", id="G1-fixed-title"),
    pytest.param("docs: update docs wording", "docs", None, False, "none", id="E2E-1-fixed-title"),
    pytest.param(
        "feat(push-safety): push checkpoints and keep work durable",
        "feat",
        "push-safety",
        False,
        "minor",
        id="G2-epic-title",
    ),
    pytest.param(
        "ci(deps): bump the github-actions group with 3 updates", "ci", "deps", False, "none", id="AC-65-group-title"
    ),
    pytest.param(
        "ci(deps): bump actions/checkout from 7.0.1 to 7.1.0", "ci", "deps", False, "none", id="AC-65-single-title"
    ),
    pytest.param("fix: handle a: b", "fix", None, False, "patch", id="subject-with-colon"),
    # E-TITLE-09 applies only with a scope: PSR's optional scope group cannot start without one.
    pytest.param("feat: x (a)!: y", "feat", None, False, "minor", id="E-TITLE-09-no-scope-paren-bang-colon"),
    pytest.param("feat!: foo(bar): baz", "feat", None, True, "breaking", id="E-TITLE-09-no-scope-bang-paren-colon"),
    # Near misses with a scope: the rule needs ")" then optional "!" then ":" then whitespace.
    pytest.param("feat(a): f(x)", "feat", "a", False, "minor", id="near-miss-paren-at-the-end"),
    pytest.param("feat(a): f(x):y", "feat", "a", False, "minor", id="near-miss-no-space-after-colon"),
    pytest.param("feat(a): f(x)!:y", "feat", "a", False, "minor", id="near-miss-no-space-after-bang-colon"),
    pytest.param("feat(a): f(x) : y", "feat", "a", False, "minor", id="near-miss-space-before-colon"),
    pytest.param("feat(a): f(x)!y", "feat", "a", False, "minor", id="near-miss-bang-without-colon"),
    pytest.param("feat(a): (x)", "feat", "a", False, "minor", id="near-miss-paren-only-subject"),
    pytest.param("feat(a): x: y", "feat", "a", False, "minor", id="near-miss-colon-without-paren"),
    pytest.param("feat(a)!: x (y)", "feat", "a", True, "breaking", id="near-miss-scope-bang-and-paren"),
]

VALID_SCOPES = [
    "a",
    "0",
    "a0",
    "0a",
    "a.b",
    "a_b",
    "a/b",
    "a,b",
    "a-b",
    "a,b,c",
    "a,",
    "a-",
    "orchestrate,proposal",
    "a.b/c_d-e,f",
]


class TestValidate:
    @pytest.mark.parametrize(("title", "commit_type", "scope", "breaking", "bump"), VALID_TITLES)
    def test_accepts_the_title_with_the_expected_verdict(
        self, rules: ct.TitleRules, title: str, commit_type: str, scope: str | None, breaking: bool, bump: str
    ) -> None:
        assert ct.validate(title, rules) == _valid_verdict(commit_type, scope, breaking, bump)

    @pytest.mark.parametrize(("commit_type", "bump"), sorted(BUMP_BY_TYPE.items()))
    def test_every_allowed_type_has_its_bump(self, rules: ct.TitleRules, commit_type: str, bump: str) -> None:
        verdict = ct.validate(f"{commit_type}: x", rules)
        assert verdict == _valid_verdict(commit_type, None, False, bump)

    @pytest.mark.parametrize("commit_type", sorted(BUMP_BY_TYPE))
    def test_bang_makes_every_allowed_type_breaking(self, rules: ct.TitleRules, commit_type: str) -> None:
        assert ct.validate(f"{commit_type}!: x", rules) == _valid_verdict(commit_type, None, True, "breaking")
        assert ct.validate(f"{commit_type}(api)!: x", rules) == _valid_verdict(commit_type, "api", True, "breaking")

    @pytest.mark.parametrize("scope", VALID_SCOPES)
    def test_scope_charset_accepts_lowercase_digits_and_punctuation_including_commas(
        self, rules: ct.TitleRules, scope: str
    ) -> None:
        assert ct.validate(f"feat({scope}): x", rules) == _valid_verdict("feat", scope, False, "minor")

    @pytest.mark.parametrize(("title", "reason"), ALL_ERROR_CASES)
    def test_rejects_the_title_with_exactly_its_message(self, rules: ct.TitleRules, title: str, reason: str) -> None:
        verdict = ct.validate(title, rules)
        assert verdict.valid is False
        assert verdict.reason == reason
        assert verdict.bump is None

    def test_length_boundary_100_is_valid_and_101_is_rejected(self, rules: ct.TitleRules) -> None:
        at_limit = _title_of_length(100)
        assert ct.validate(at_limit, rules).valid is True
        over_limit = ct.validate(_title_of_length(101), rules)
        assert over_limit.valid is False
        assert over_limit.reason == "invalid PR title: title is 101 characters; the limit is 100"

    def test_length_counts_characters_not_bytes(self, rules: ct.TitleRules) -> None:
        at_limit = _title_of_length(100, "docs: ", "\u00ef")
        assert len(at_limit.encode("utf-8")) > 100
        assert ct.validate(at_limit, rules).valid is True

    def test_enforce_length_false_validates_the_final_squash_string(self, rules: ct.TitleRules) -> None:
        squash_title = _title_of_length(100) + " (#12)"
        assert len(squash_title) == 106
        rejected = ct.validate(squash_title, rules)
        assert rejected.reason == "invalid PR title: title is 106 characters; the limit is 100"
        assert ct.validate(squash_title, rules, enforce_length=False) == _valid_verdict("feat", None, False, "minor")

    def test_enforce_length_false_accepts_the_spec_edge_case(self, rules: ct.TitleRules) -> None:
        verdict = ct.validate("feat: x (#12)", rules, enforce_length=False)
        assert verdict == _valid_verdict("feat", None, False, "minor")

    @pytest.mark.parametrize(
        ("title", "reason"),
        [
            pytest.param("Feat: " + "y" * 120, 'invalid PR title: type "Feat" is not allowed', id="type"),
            pytest.param("feat: a\n" + "y" * 120, MSG_CONTROL, id="control-character"),
            pytest.param("feat:" + "y" * 120, MSG_SEPARATOR, id="separator"),
            pytest.param("feat:  " + "y" * 120, MSG_WHITESPACE, id="whitespace"),
            pytest.param("fix: BREAKING CHANGE: " + "y" * 120, MSG_BREAKING_SUBJECT, id="breaking-subject"),
            pytest.param("fix: [skip ci] " + "y" * 120, MSG_SKIP_DIRECTIVE, id="skip-directive"),
            pytest.param(f"fix: {EM_DASH} " + "y" * 120, MSG_EM_DASH, id="em-dash"),
        ],
    )
    def test_enforce_length_false_still_applies_every_other_check(
        self, rules: ct.TitleRules, title: str, reason: str
    ) -> None:
        verdict = ct.validate(title, rules, enforce_length=False)
        assert verdict.valid is False
        assert verdict.reason == reason

    @pytest.mark.parametrize(
        "title",
        [
            pytest.param("feat(a): foo(bar): baz", id="short"),
            pytest.param(_title_of_length(130, "feat(a): foo(bar): "), id="over-the-length-limit"),
        ],
    )
    def test_enforce_length_false_does_not_disable_the_ambiguity_check(self, rules: ct.TitleRules, title: str) -> None:
        verdict = ct.validate(title, rules, enforce_length=False)
        assert verdict.valid is False
        assert verdict.reason == MSG_AMBIGUOUS
        assert verdict.bump is None

    def test_the_pr_number_suffix_of_a_squash_string_never_triggers_the_ambiguity_check(
        self, rules: ct.TitleRules
    ) -> None:
        # " (#12)" ends in ")" with nothing after it, so the suffix alone cannot form `): `.
        squash_title = "feat(a): x (#12)"
        assert ct.validate(squash_title, rules, enforce_length=False) == _valid_verdict("feat", "a", False, "minor")

    def test_rules_decide_the_types_the_bumps_and_the_allowed_line(self, tmp_path: Path) -> None:
        path = _write_pyproject(tmp_path, _pyproject_text(("zeta", "fixup", "fix"), ("fixup",), ("fix",)))
        custom = ct.load_rules(path)
        assert ct.validate("zeta: x", custom) == _valid_verdict("zeta", None, False, "none")
        assert ct.validate("fixup: x", custom) == _valid_verdict("fixup", None, False, "minor")
        assert ct.validate("fix: x", custom) == _valid_verdict("fix", None, False, "patch")
        assert ct.validate("fixup(api)!: x", custom) == _valid_verdict("fixup", "api", True, "breaking")
        rejected = ct.validate("feat: x", custom)
        assert rejected.reason == 'invalid PR title: type "feat" is not allowed'

    def test_a_missing_minor_tags_key_gives_feat_the_bump_none(self, tmp_path: Path) -> None:
        path = _write_pyproject(tmp_path, _pyproject_text(ALLOWED_TYPES, None, PATCH_TYPES))
        without_minor = ct.load_rules(path)
        assert ct.validate("feat: x", without_minor) == _valid_verdict("feat", None, False, "none")
        assert ct.validate("fix: x", without_minor) == _valid_verdict("fix", None, False, "patch")
        assert ct.validate("feat!: x", without_minor) == _valid_verdict("feat", None, True, "breaking")

    def test_a_missing_patch_tags_key_gives_fix_the_bump_none(self, tmp_path: Path) -> None:
        path = _write_pyproject(tmp_path, _pyproject_text(ALLOWED_TYPES, MINOR_TYPES, None))
        without_patch = ct.load_rules(path)
        assert ct.validate("fix: x", without_patch) == _valid_verdict("fix", None, False, "none")
        assert ct.validate("feat: x", without_patch) == _valid_verdict("feat", None, False, "minor")

    def test_both_bump_keys_missing_leave_every_unbanged_type_at_none(self, tmp_path: Path) -> None:
        path = _write_pyproject(tmp_path, _pyproject_text(ALLOWED_TYPES, None, None))
        bare = ct.load_rules(path)
        for commit_type in ALLOWED_TYPES:
            assert ct.validate(f"{commit_type}: x", bare) == _valid_verdict(commit_type, None, False, "none")


# ---------------------------------------------------------------------------
# main(): streams, exit codes, options (AC-1 to AC-6).
# ---------------------------------------------------------------------------


class TestMainVerdicts:
    def test_ac1_valid_title_prints_exactly_the_verdict_and_exits_0(
        self, capsys: pytest.CaptureFixture[str], pyproject: Path
    ) -> None:
        outcome = _check(capsys, pyproject, "feat(release): add merge gate")
        assert outcome == Outcome(0, "valid: feat(release): add merge gate\nbump: minor\n", "")

    @pytest.mark.parametrize(("commit_type", "bump"), sorted(BUMP_BY_TYPE.items()))
    def test_ac2_every_type_prints_its_bump(
        self, capsys: pytest.CaptureFixture[str], pyproject: Path, commit_type: str, bump: str
    ) -> None:
        outcome = _check(capsys, pyproject, f"{commit_type}: x")
        assert outcome == Outcome(0, f"valid: {commit_type}: x\nbump: {bump}\n", "")

    @pytest.mark.parametrize("title", ["feat!: x", "fix(api)!: x"])
    def test_ac3_bang_titles_print_bump_breaking(
        self, capsys: pytest.CaptureFixture[str], pyproject: Path, title: str
    ) -> None:
        assert _check(capsys, pyproject, title) == Outcome(0, f"valid: {title}\nbump: breaking\n", "")

    @pytest.mark.parametrize(("title", "commit_type", "scope", "breaking", "bump"), VALID_TITLES)
    def test_every_valid_title_prints_the_verdict_lines(
        self,
        capsys: pytest.CaptureFixture[str],
        pyproject: Path,
        title: str,
        commit_type: str,
        scope: str | None,
        breaking: bool,
        bump: str,
    ) -> None:
        assert _check(capsys, pyproject, title) == Outcome(0, f"valid: {title}\nbump: {bump}\n", "")

    @pytest.mark.parametrize(("title", "reason"), ALL_ERROR_CASES)
    def test_ac4_invalid_title_prints_message_expected_and_allowed_lines_and_exits_1(
        self, capsys: pytest.CaptureFixture[str], pyproject: Path, title: str, reason: str
    ) -> None:
        assert _check(capsys, pyproject, title) == Outcome(1, "", _failure_stderr(reason))

    def test_the_rules_of_the_given_pyproject_drive_the_allowed_line(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        path = _write_pyproject(tmp_path, _pyproject_text(("zeta", "fixup", "fix"), ("fixup",), ("fix",)))
        outcome = _check(capsys, path, "feat: x")
        assert outcome == Outcome(
            1,
            "",
            'invalid PR title: type "feat" is not allowed\n'
            "expected: <type>[(<scope>)][!]: <subject>\n"
            "allowed types: zeta, fixup, fix\n",
        )
        assert _check(capsys, path, "fixup: x") == Outcome(0, "valid: fixup: x\nbump: minor\n", "")

    def test_a_missing_minor_tags_key_prints_bump_none_for_feat_and_exits_0(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        path = _write_pyproject(tmp_path, _pyproject_text(ALLOWED_TYPES, None, PATCH_TYPES))
        assert _check(capsys, path, "feat: x") == Outcome(0, "valid: feat: x\nbump: none\n", "")
        assert _check(capsys, path, "fix: x") == Outcome(0, "valid: fix: x\nbump: patch\n", "")

    def test_missing_minor_and_patch_keys_still_exit_0_for_every_type(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        path = _write_pyproject(tmp_path, _pyproject_text(("feat", "fix"), None, None))
        assert _check(capsys, path, "feat!: x") == Outcome(0, "valid: feat!: x\nbump: breaking\n", "")
        assert _check(capsys, path, "fix: x") == Outcome(0, "valid: fix: x\nbump: none\n", "")


class TestTitleSources:
    def test_title_env_reads_the_named_variable(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, pyproject: Path
    ) -> None:
        monkeypatch.setenv("PR_TITLE", "feat(release): add merge gate")
        outcome = _run_main(capsys, ["--title-env", "PR_TITLE", "--pyproject", str(pyproject)])
        assert outcome == Outcome(0, "valid: feat(release): add merge gate\nbump: minor\n", "")

    def test_title_env_reads_whichever_variable_is_named(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, pyproject: Path
    ) -> None:
        monkeypatch.setenv("PR_TITLE", "feat: from the other variable")
        monkeypatch.setenv("SQUASH_TITLE", "fix: from the named variable")
        outcome = _run_main(capsys, ["--title-env", "SQUASH_TITLE", "--pyproject", str(pyproject)])
        assert outcome == Outcome(0, "valid: fix: from the named variable\nbump: patch\n", "")

    def test_title_and_title_env_give_the_same_failure(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, pyproject: Path
    ) -> None:
        monkeypatch.setenv("PR_TITLE", "Add release automation")
        from_env = _run_main(capsys, ["--title-env", "PR_TITLE", "--pyproject", str(pyproject)])
        from_flag = _check(capsys, pyproject, "Add release automation")
        assert from_env == from_flag == Outcome(1, "", _failure_stderr(MSG_SHAPE))

    def test_title_env_value_starting_with_a_dash_is_a_title_not_an_option(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, pyproject: Path
    ) -> None:
        monkeypatch.setenv("PR_TITLE", "-x")
        outcome = _run_main(capsys, ["--title-env", "PR_TITLE", "--pyproject", str(pyproject)])
        assert outcome == Outcome(1, "", _failure_stderr(MSG_SHAPE))

    def test_title_env_set_but_empty_is_an_empty_title(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, pyproject: Path
    ) -> None:
        monkeypatch.setenv("PR_TITLE", "")
        outcome = _run_main(capsys, ["--title-env", "PR_TITLE", "--pyproject", str(pyproject)])
        assert outcome == Outcome(1, "", _failure_stderr(MSG_EMPTY))

    def test_title_env_value_with_a_newline_is_a_control_character_failure(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, pyproject: Path
    ) -> None:
        monkeypatch.setenv("PR_TITLE", "feat: x\nBREAKING CHANGE: y")
        outcome = _run_main(capsys, ["--title-env", "PR_TITLE", "--pyproject", str(pyproject)])
        assert outcome == Outcome(1, "", _failure_stderr(MSG_CONTROL))

    def test_title_flag_accepts_the_equals_form_make_check_title_uses(
        self, capsys: pytest.CaptureFixture[str], pyproject: Path
    ) -> None:
        outcome = _run_main(capsys, ["--title=feat(release): add merge gate", "--pyproject", str(pyproject)])
        assert outcome == Outcome(0, "valid: feat(release): add merge gate\nbump: minor\n", "")

    def test_empty_title_flag_is_e_title_01_not_a_usage_error(
        self, capsys: pytest.CaptureFixture[str], pyproject: Path
    ) -> None:
        assert _check(capsys, pyproject, "") == Outcome(1, "", _failure_stderr(MSG_EMPTY))

    @pytest.mark.parametrize("name", ["PR_TITLE", "SQUASH_TITLE"])
    def test_ac6_unset_title_env_is_e_title_25_and_exits_2(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, pyproject: Path, name: str
    ) -> None:
        monkeypatch.delenv(name, raising=False)
        outcome = _run_main(capsys, ["--title-env", name, "--pyproject", str(pyproject)])
        assert outcome == Outcome(2, "", f"error: environment variable {name} is not set\n")

    @pytest.mark.parametrize(
        ("argv", "fragment"),
        [
            pytest.param([], "one of the arguments --title --title-env is required", id="neither"),
            pytest.param(
                ["--title", "feat: x", "--title-env", "PR_TITLE"],
                "argument --title-env: not allowed with argument --title",
                id="both",
            ),
            pytest.param(["--pyproject", "pyproject.toml"], "one of the arguments", id="only-pyproject"),
            pytest.param(["--title", "feat: x", "--bogus"], "unrecognized arguments: --bogus", id="unknown-option"),
        ],
    )
    def test_ac6_usage_errors_exit_2_with_the_argparse_usage_text(
        self, capsys: pytest.CaptureFixture[str], argv: list[str], fragment: str
    ) -> None:
        outcome = _run_usage(capsys, argv)
        assert outcome.code == 2
        assert outcome.out == ""
        assert outcome.err.startswith("usage: conventional_title.py")
        assert "conventional_title.py: error: " in outcome.err
        assert fragment in outcome.err

    def test_help_text_is_section_14_1_verbatim(self, capsys: pytest.CaptureFixture[str]) -> None:
        outcome = _run_usage(capsys, ["--help"])
        assert outcome == Outcome(0, HELP_TEXT, "")

    def test_short_help_flag_prints_the_same_text(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert _run_usage(capsys, ["-h"]) == Outcome(0, HELP_TEXT, "")


class TestPyprojectOption:
    def test_default_is_pyproject_toml_in_the_current_directory(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, pyproject: Path
    ) -> None:
        monkeypatch.chdir(tmp_path)
        outcome = _run_main(capsys, ["--title", "feat: x"])
        assert outcome == Outcome(0, "valid: feat: x\nbump: minor\n", "")

    def test_the_option_overrides_the_current_directory(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        here = tmp_path / "here"
        there = tmp_path / "there"
        here.mkdir()
        there.mkdir()
        _write_pyproject(here, _pyproject_text(("zeta",), (), ()))
        elsewhere = _write_pyproject(there, _pyproject_text(("alpha",), (), ()))
        monkeypatch.chdir(here)
        outcome = _run_main(capsys, ["--title", "alpha: x", "--pyproject", str(elsewhere)])
        assert outcome == Outcome(0, "valid: alpha: x\nbump: none\n", "")

    @pytest.mark.parametrize(("text", "message"), CONFIG_ERROR_CASES)
    def test_ac5_config_errors_print_the_message_only_and_exit_3(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path, text: str | None, message: str
    ) -> None:
        path = _config_path(tmp_path, text)
        outcome = _run_main(capsys, ["--title", "feat: x", "--pyproject", str(path)])
        assert outcome == Outcome(3, "", f"{message}\n")

    def test_ac5_invalid_toml_prints_the_toml_detail_and_exits_3(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        path = _write_pyproject(tmp_path, INVALID_TOML)
        outcome = _run_main(capsys, ["--title", "feat: x", "--pyproject", str(path)])
        detail = _toml_detail(INVALID_TOML)
        assert outcome == Outcome(3, "", f"config error: pyproject.toml is not valid TOML: {detail}\n")

    def test_ac5_missing_default_pyproject_is_e_title_20(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.chdir(tmp_path)
        outcome = _run_main(capsys, ["--title", "feat: x"])
        assert outcome == Outcome(3, "", "config error: pyproject.toml not found\n")

    def test_a_config_error_takes_precedence_over_the_title_checks(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        missing = tmp_path / "pyproject.toml"
        outcome = _run_main(capsys, ["--title", "", "--pyproject", str(missing)])
        assert outcome == Outcome(3, "", "config error: pyproject.toml not found\n")

    def test_the_title_is_read_before_the_config_is_loaded(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("PR_TITLE", raising=False)
        missing = tmp_path / "pyproject.toml"
        outcome = _run_main(capsys, ["--title-env", "PR_TITLE", "--pyproject", str(missing)])
        assert outcome == Outcome(2, "", "error: environment variable PR_TITLE is not set\n")


# ---------------------------------------------------------------------------
# Config errors never escape as another exception: every failure to read or to
# interpret pyproject.toml is a ConfigError from load_rules and exit 3 from main,
# with the single message on stderr and nothing on stdout.
# ---------------------------------------------------------------------------

CANNOT_READ_PREFIX = "config error: cannot read pyproject.toml: "
CONFIG_ERROR_PREFIX = "config error: "
NON_UTF8_BYTES = b"\xff\xfe"

STANDARD_ALLOWED_RAW = json.dumps(list(ALLOWED_TYPES))
VALID_MINOR_RAW = json.dumps(list(MINOR_TYPES))
VALID_PATCH_RAW = json.dumps(list(PATCH_TYPES))

# Raw TOML for a pyproject whose `commit_parser_options` is not a table somewhere on the way down.
NOT_A_TABLE_PYPROJECTS = [
    pytest.param('tool = "x"\n', id="tool-is-a-string"),
    pytest.param("tool = [1, 2]\n", id="tool-is-a-list"),
    pytest.param('[tool]\nsemantic_release = "x"\n', id="semantic-release-is-a-string"),
    pytest.param('[tool.semantic_release]\ncommit_parser_options = "x"\n', id="commit-parser-options-is-a-string"),
    pytest.param("[tool.semantic_release]\ncommit_parser_options = 5\n", id="commit-parser-options-is-an-int"),
]

# `allowed_tags` members that are not strings: the E-TITLE-24 text with str() of the member.
NON_STRING_ALLOWED_TAGS = [
    ("int-member", '[5, "feat"]', "5"),
    ("bool-member", '["feat", true]', "True"),
    ("float-member", '[1.5, "feat"]', "1.5"),
    ("list-member", '[["x"], "feat"]', "['x']"),
    ("table-member", '[{ a = 1 }, "feat"]', "{'a': 1}"),
]

# `minor_tags` or `patch_tags` that is not a list, or has a member that is not a string.
NOT_A_LIST_OF_STRINGS = [
    ("int", "5"),
    ("bool", "true"),
    ("string", '"feat"'),
    ("table", "{ feat = true }"),
    ("list-of-ints", "[5]"),
    ("mixed-list", '["feat", 5]'),
    ("nested-list", '[["feat"]]'),
    ("list-of-tables", '[{ name = "feat" }]'),
]

MSG_ALLOWED_TAGS_MISSING = (
    "config error: [tool.semantic_release.commit_parser_options].allowed_tags is missing or empty"
)

# Rows of (pyproject text, exact message). The tag type check comes after E-TITLE-22 and
# E-TITLE-24 and before the E-TITLE-23 subset test, and minor_tags comes before patch_tags.
TAG_TYPE_CASES = [
    pytest.param(
        _pyproject_raw(
            STANDARD_ALLOWED_RAW,
            raw if key == "minor_tags" else VALID_MINOR_RAW,
            raw if key == "patch_tags" else VALID_PATCH_RAW,
        ),
        f"config error: {key} must be a list of strings",
        id=f"{key}-{shape}",
    )
    for key in ("minor_tags", "patch_tags")
    for shape, raw in NOT_A_LIST_OF_STRINGS
]

TAG_ORDER_CASES = [
    pytest.param(
        _pyproject_raw("[]", "5", None),
        MSG_ALLOWED_TAGS_MISSING,
        id="order-allowed-missing-before-tag-type",
    ),
    pytest.param(
        _pyproject_raw('["Feat"]', "5", None),
        'config error: allowed_tags entry "Feat" must match [a-z]+',
        id="order-allowed-entry-before-tag-type",
    ),
    pytest.param(
        _pyproject_raw('[5, "feat"]', "5", "5"),
        'config error: allowed_tags entry "5" must match [a-z]+',
        id="order-non-string-allowed-entry-before-tag-type",
    ),
    pytest.param(
        _pyproject_raw(STANDARD_ALLOWED_RAW, '["security", 5]', None),
        "config error: minor_tags must be a list of strings",
        id="order-minor-type-before-minor-subset",
    ),
    pytest.param(
        _pyproject_raw(STANDARD_ALLOWED_RAW, None, '["security", 5]'),
        "config error: patch_tags must be a list of strings",
        id="order-patch-type-before-patch-subset",
    ),
    pytest.param(
        _pyproject_raw(STANDARD_ALLOWED_RAW, '"security"', None),
        "config error: minor_tags must be a list of strings",
        id="order-not-a-list-before-minor-subset",
    ),
    pytest.param(
        _pyproject_raw(STANDARD_ALLOWED_RAW, "5", "5"),
        "config error: minor_tags must be a list of strings",
        id="order-minor-before-patch",
    ),
    pytest.param(
        _pyproject_raw(STANDARD_ALLOWED_RAW, VALID_MINOR_RAW, "5"),
        "config error: patch_tags must be a list of strings",
        id="order-patch-reported-when-minor-is-fine",
    ),
]

EXACT_CONFIG_ERROR_CASES = [
    *(
        pytest.param(
            _pyproject_raw(raw, VALID_MINOR_RAW, VALID_PATCH_RAW),
            f'config error: allowed_tags entry "{member}" must match [a-z]+',
            id=f"allowed-tags-{shape}",
        )
        for shape, raw, member in NON_STRING_ALLOWED_TAGS
    ),
    *TAG_TYPE_CASES,
    *TAG_ORDER_CASES,
]


def _os_error_text(path: Path) -> str:
    """The `OSError.strerror` that opening `path` for reading gives."""
    try:
        path.open("rb").close()
    except OSError as exc:
        assert exc.strerror is not None
        return exc.strerror
    raise AssertionError("opening the path was expected to fail")


def _decode_error_reason(data: bytes) -> str:
    """The `UnicodeDecodeError.reason` that decoding `data` as UTF-8 gives."""
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        return exc.reason
    raise AssertionError("decoding the bytes was expected to fail")


def _unreadable_pyproject(tmp_path: Path, kind: str) -> tuple[Path, str]:
    """A pyproject.toml that cannot be read, and the system text its message must carry."""
    path = tmp_path / "pyproject.toml"
    if kind == "directory":
        path.mkdir()
        return path, _os_error_text(path)
    path.write_bytes(NON_UTF8_BYTES)
    return path, _decode_error_reason(NON_UTF8_BYTES)


def _assert_single_config_error_line(outcome: Outcome) -> str:
    """Exit 3, nothing on stdout, exactly one `config error: ...` line on stderr; returns that line."""
    assert outcome.code == 3
    assert outcome.out == ""
    assert outcome.err.endswith("\n")
    assert outcome.err.count("\n") == 1
    message = outcome.err.removesuffix("\n")
    assert message.startswith(CONFIG_ERROR_PREFIX)
    return message


class TestConfigErrorsNeverEscape:
    @pytest.mark.parametrize("kind", ["directory", "non-utf-8-bytes"])
    def test_load_rules_reports_an_unreadable_file_as_a_config_error_with_the_system_text(
        self, tmp_path: Path, kind: str
    ) -> None:
        # `system_text` is computed here, by opening the same path (`OSError.strerror`) or decoding the
        # same bytes (`UnicodeDecodeError.reason`), so the whole message is compared, not a fragment.
        path, system_text = _unreadable_pyproject(tmp_path, kind)
        with pytest.raises(ct.ConfigError) as excinfo:
            ct.load_rules(path)
        assert str(excinfo.value) == f"{CANNOT_READ_PREFIX}{system_text}"

    @pytest.mark.parametrize("kind", ["directory", "non-utf-8-bytes"])
    def test_main_exits_3_with_the_single_cannot_read_message_for_an_unreadable_file(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path, kind: str
    ) -> None:
        path, system_text = _unreadable_pyproject(tmp_path, kind)
        outcome = _run_main(capsys, ["--title", "feat: x", "--pyproject", str(path)])
        assert _assert_single_config_error_line(outcome) == f"{CANNOT_READ_PREFIX}{system_text}"
        assert outcome == Outcome(3, "", f"{CANNOT_READ_PREFIX}{system_text}\n")

    def test_a_missing_file_stays_e_title_20_and_not_a_read_failure(self, tmp_path: Path) -> None:
        with pytest.raises(ct.ConfigError) as excinfo:
            ct.load_rules(tmp_path / "pyproject.toml")
        assert str(excinfo.value) == "config error: pyproject.toml not found"

    @pytest.mark.parametrize("text", NOT_A_TABLE_PYPROJECTS)
    def test_load_rules_reports_a_value_that_is_not_a_table_as_a_config_error(self, tmp_path: Path, text: str) -> None:
        with pytest.raises(ct.ConfigError) as excinfo:
            ct.load_rules(_write_pyproject(tmp_path, text))
        message = str(excinfo.value)
        assert message.startswith(CONFIG_ERROR_PREFIX)
        assert "\n" not in message

    @pytest.mark.parametrize("text", NOT_A_TABLE_PYPROJECTS)
    def test_main_exits_3_with_the_single_message_for_a_value_that_is_not_a_table(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path, text: str
    ) -> None:
        path = _write_pyproject(tmp_path, text)
        _assert_single_config_error_line(_run_main(capsys, ["--title", "feat: x", "--pyproject", str(path)]))

    @pytest.mark.parametrize(("text", "message"), EXACT_CONFIG_ERROR_CASES)
    def test_load_rules_raises_config_error_with_the_exact_message(
        self, tmp_path: Path, text: str, message: str
    ) -> None:
        with pytest.raises(ct.ConfigError) as excinfo:
            ct.load_rules(_write_pyproject(tmp_path, text))
        assert str(excinfo.value) == message

    @pytest.mark.parametrize(("text", "message"), EXACT_CONFIG_ERROR_CASES)
    def test_main_exits_3_with_only_the_exact_message_on_stderr(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path, text: str, message: str
    ) -> None:
        path = _write_pyproject(tmp_path, text)
        outcome = _run_main(capsys, ["--title", "feat: x", "--pyproject", str(path)])
        assert outcome == Outcome(3, "", f"{message}\n")

    @pytest.mark.parametrize("key", ["minor_tags", "patch_tags"])
    def test_an_empty_list_and_a_missing_key_are_still_fine(self, tmp_path: Path, key: str) -> None:
        # The list-of-strings check applies only to a key that is present: an empty list and a missing key stay valid.
        minor = "[]" if key == "minor_tags" else None
        patch = "[]" if key == "patch_tags" else None
        path = _write_pyproject(tmp_path, _pyproject_raw(STANDARD_ALLOWED_RAW, minor, patch))
        assert ct.load_rules(path).allowed_types == ALLOWED_TYPES


# ---------------------------------------------------------------------------
# `allowed_tags` that is not a list (a string, a number, a boolean, a table) is
# the E-TITLE-22 error: it must never be iterated as if it were a list, which would
# raise TypeError, split a string into letters, or accept the keys of a table.
# ---------------------------------------------------------------------------

NOT_A_LIST_ALLOWED_SHAPES = [
    ("string", '"feat"'),
    ("int", "5"),
    ("bool", "true"),
    ("float", "1.5"),
    ("table", "{ feat = true }"),
]

# Each shape twice: next to valid `minor_tags` and `patch_tags` lists, and alone.
NOT_A_LIST_ALLOWED_PYPROJECTS = [
    pytest.param(_pyproject_raw(raw, minor, patch), id=f"{shape}-{variant}")
    for shape, raw in NOT_A_LIST_ALLOWED_SHAPES
    for variant, minor, patch in (
        ("with-minor-and-patch", VALID_MINOR_RAW, VALID_PATCH_RAW),
        ("alone", None, None),
    )
]

NOT_A_LIST_ALLOWED_SCRIPT_PYPROJECTS = [
    pytest.param(_pyproject_raw(raw, VALID_MINOR_RAW, VALID_PATCH_RAW), id=shape)
    for shape, raw in NOT_A_LIST_ALLOWED_SHAPES
]


class TestAllowedTagsThatIsNotAList:
    @pytest.mark.parametrize("text", NOT_A_LIST_ALLOWED_PYPROJECTS)
    def test_load_rules_raises_the_allowed_tags_missing_message(self, tmp_path: Path, text: str) -> None:
        with pytest.raises(ct.ConfigError) as excinfo:
            ct.load_rules(_write_pyproject(tmp_path, text))
        assert str(excinfo.value) == MSG_ALLOWED_TAGS_MISSING

    @pytest.mark.parametrize("text", NOT_A_LIST_ALLOWED_PYPROJECTS)
    def test_main_exits_3_with_the_single_allowed_tags_missing_message(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path, text: str
    ) -> None:
        path = _write_pyproject(tmp_path, text)
        outcome = _run_main(capsys, ["--title", "feat: x", "--pyproject", str(path)])
        assert _assert_single_config_error_line(outcome) == MSG_ALLOWED_TAGS_MISSING
        assert outcome == Outcome(3, "", f"{MSG_ALLOWED_TAGS_MISSING}\n")
        assert "Traceback" not in outcome.err

    @pytest.mark.parametrize("text", NOT_A_LIST_ALLOWED_SCRIPT_PYPROJECTS)
    def test_the_script_exits_3_with_the_single_allowed_tags_missing_message(self, tmp_path: Path, text: str) -> None:
        path = _write_pyproject(tmp_path, text)
        result = _run_tool("--title", "feat: x", "--pyproject", str(path))
        assert result.returncode == 3
        assert result.stdout == ""
        assert result.stderr == f"{MSG_ALLOWED_TAGS_MISSING}\n"
        assert "Traceback" not in result.stderr


# ---------------------------------------------------------------------------
# Parser limits: a pyproject that nests too deeply or holds an absurd integer
# makes tomllib raise RecursionError or ValueError. It is the same config error
# as invalid TOML, never a traceback.
# ---------------------------------------------------------------------------

NOT_VALID_TOML_PREFIX = "config error: pyproject.toml is not valid TOML: "
# tomllib takes two or three interpreter frames per nesting level (measured: 497 nested
# arrays and 331 nested inline tables exhaust the default limit of 1000 on CPython 3.12,
# 3.14 and 3.15), so a depth equal to the recursion limit always exhausts it.
NESTING_DEPTH = sys.getrecursionlimit()
# CPython refuses to convert an integer of more than 4300 digits by default.
INTEGER_DIGITS = 4301

PARSER_LIMIT_PYPROJECTS = [
    pytest.param("x = " + "[" * NESTING_DEPTH + "]" * NESTING_DEPTH + "\n", id="nested-arrays"),
    pytest.param("x = " + "{a=" * NESTING_DEPTH + "1" + "}" * NESTING_DEPTH + "\n", id="nested-inline-tables"),
    pytest.param("x = 1" + "0" * (INTEGER_DIGITS - 1) + "\n", id="integer-over-the-digit-limit"),
]


def _assert_not_valid_toml_message(message: str) -> None:
    assert message.startswith(NOT_VALID_TOML_PREFIX)
    assert "\n" not in message
    assert message.removeprefix(NOT_VALID_TOML_PREFIX).strip() != ""


class TestParserLimitsAreConfigErrors:
    @pytest.mark.parametrize("text", PARSER_LIMIT_PYPROJECTS)
    def test_load_rules_raises_config_error_instead_of_the_parser_exception(self, tmp_path: Path, text: str) -> None:
        with pytest.raises(ct.ConfigError) as excinfo:
            ct.load_rules(_write_pyproject(tmp_path, text))
        _assert_not_valid_toml_message(str(excinfo.value))

    @pytest.mark.parametrize("text", PARSER_LIMIT_PYPROJECTS)
    def test_main_exits_3_with_the_single_not_valid_toml_message(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path, text: str
    ) -> None:
        path = _write_pyproject(tmp_path, text)
        outcome = _run_main(capsys, ["--title", "feat: x", "--pyproject", str(path)])
        _assert_not_valid_toml_message(_assert_single_config_error_line(outcome))
        assert "Traceback" not in outcome.err

    @pytest.mark.parametrize("text", PARSER_LIMIT_PYPROJECTS)
    def test_the_script_exits_3_and_prints_no_traceback(self, tmp_path: Path, text: str) -> None:
        path = _write_pyproject(tmp_path, text)
        result = _run_tool("--title", "feat: x", "--pyproject", str(path))
        assert result.returncode == 3
        assert result.stdout == ""
        assert "Traceback" not in result.stderr
        assert result.stderr.count("\n") == 1
        _assert_not_valid_toml_message(result.stderr.removesuffix("\n"))


# ---------------------------------------------------------------------------
# Text taken from the pyproject is untrusted: a config error renders it as an
# escaped JSON string, so it stays on one line and never starts a workflow command.
# ---------------------------------------------------------------------------

# Rows of (TOML source of the second `allowed_tags` entry, exact message). The messages
# hold a literal backslash and letter where the entry holds a control character.
UNTRUSTED_ENTRY_CASES = [
    pytest.param(
        '"A\\n::warning::x"',
        'config error: allowed_tags entry "A\\n::warning::x" must match [a-z]+',
        id="newline-and-workflow-command",
    ),
    pytest.param('"A\\rB"', 'config error: allowed_tags entry "A\\rB" must match [a-z]+', id="carriage-return"),
    pytest.param('"A\\tB"', 'config error: allowed_tags entry "A\\tB" must match [a-z]+', id="tab"),
    pytest.param('"A\\u0007B"', 'config error: allowed_tags entry "A\\u0007B" must match [a-z]+', id="bell"),
    pytest.param("'A\"B'", 'config error: allowed_tags entry "A\\"B" must match [a-z]+', id="double-quote"),
    pytest.param("'A\\B'", 'config error: allowed_tags entry "A\\\\B" must match [a-z]+', id="backslash"),
    pytest.param('"Feat"', 'config error: allowed_tags entry "Feat" must match [a-z]+', id="ordinary-entry"),
]


class TestUntrustedTextInConfigErrors:
    @pytest.mark.parametrize(("entry", "message"), UNTRUSTED_ENTRY_CASES)
    def test_load_rules_renders_the_entry_as_an_escaped_json_string(
        self, tmp_path: Path, entry: str, message: str
    ) -> None:
        path = _write_pyproject(tmp_path, _pyproject_raw(f'["feat", {entry}]', None, None))
        with pytest.raises(ct.ConfigError) as excinfo:
            ct.load_rules(path)
        assert str(excinfo.value) == message

    @pytest.mark.parametrize(("entry", "message"), UNTRUSTED_ENTRY_CASES)
    def test_main_prints_the_single_line_and_no_line_can_start_a_workflow_command(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        entry: str,
        message: str,
    ) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        path = _write_pyproject(tmp_path, _pyproject_raw(f'["feat", {entry}]', None, None))
        outcome = _run_main(capsys, ["--title", "feat: x", "--pyproject", str(path)])
        assert outcome == Outcome(3, "", f"{message}\n")
        assert not any(line.startswith("::") for line in (outcome.out + outcome.err).splitlines())

    def test_the_tag_list_of_a_subset_error_is_escaped_the_same_way(self, tmp_path: Path) -> None:
        path = _write_pyproject(tmp_path, _pyproject_raw(STANDARD_ALLOWED_RAW, None, '["A\\n::warning::x"]'))
        with pytest.raises(ct.ConfigError) as excinfo:
            ct.load_rules(path)
        assert str(excinfo.value) == 'config error: patch_tags lists ["A\\n::warning::x"] not in allowed_tags'


# ---------------------------------------------------------------------------
# --help is the Section 14.1 text at any terminal width: the usage line and the
# option lines are not re-wrapped by argparse.
# ---------------------------------------------------------------------------

TERMINAL_WIDTHS = [
    pytest.param("40", id="columns-40"),
    pytest.param("200", id="columns-200"),
    pytest.param(None, id="columns-unset"),
]


def _set_columns(monkeypatch: pytest.MonkeyPatch, columns: str | None) -> None:
    """Make the terminal width COLUMNS (or leave it unset, which argparse resolves to 80 off a terminal)."""
    if columns is None:
        monkeypatch.delenv("COLUMNS", raising=False)
    else:
        monkeypatch.setenv("COLUMNS", columns)


class TestHelpAtAnyTerminalWidth:
    @pytest.mark.parametrize("columns", TERMINAL_WIDTHS)
    def test_in_process_help_is_section_14_1_verbatim(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, columns: str | None
    ) -> None:
        _set_columns(monkeypatch, columns)
        assert _run_usage(capsys, ["--help"]) == Outcome(0, HELP_TEXT, "")

    @pytest.mark.parametrize("columns", TERMINAL_WIDTHS)
    def test_the_script_help_is_section_14_1_verbatim(
        self, monkeypatch: pytest.MonkeyPatch, columns: str | None
    ) -> None:
        _set_columns(monkeypatch, columns)
        result = _run_tool("--help")
        assert result.returncode == 0
        assert result.stdout == HELP_TEXT
        assert result.stderr == ""


# ---------------------------------------------------------------------------
# AC-8: annotation and step summary.
# ---------------------------------------------------------------------------


class TestGithubActionsOutput:
    def test_ac8_invalid_title_also_prints_the_error_annotation(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, pyproject: Path
    ) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        outcome = _check(capsys, pyproject, "Feat: x")
        reason = 'invalid PR title: type "Feat" is not allowed'
        assert outcome.code == 1
        annotation_lines = [line for line in (outcome.out + outcome.err).splitlines() if line.startswith("::")]
        assert annotation_lines == [f"::error title=PR title::{reason}"]
        stderr_lines = outcome.err.splitlines()
        assert reason in stderr_lines
        assert EXPECTED_LINE in stderr_lines
        assert ALLOWED_LINE in stderr_lines

    @pytest.mark.parametrize(("title", "reason"), ERROR_TABLE)
    def test_ac8_every_error_row_is_annotated_with_its_message(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        pyproject: Path,
        title: str,
        reason: str,
    ) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        outcome = _check(capsys, pyproject, title)
        assert outcome.code == 1
        assert (outcome.out + outcome.err).splitlines().count(f"::error title=PR title::{reason}") == 1

    @pytest.mark.parametrize("value", [None, "false"])
    def test_ac8_no_annotation_unless_github_actions_is_true(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        pyproject: Path,
        value: str | None,
    ) -> None:
        if value is not None:
            monkeypatch.setenv("GITHUB_ACTIONS", value)
        outcome = _check(capsys, pyproject, "Feat: x")
        assert outcome == Outcome(1, "", _failure_stderr('invalid PR title: type "Feat" is not allowed'))

    def test_ac8_a_valid_title_prints_no_annotation(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, pyproject: Path
    ) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        outcome = _check(capsys, pyproject, "feat(release): add merge gate")
        assert outcome == Outcome(0, "valid: feat(release): add merge gate\nbump: minor\n", "")

    def test_ac8_the_valid_verdict_is_appended_to_the_step_summary(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        pyproject: Path,
    ) -> None:
        summary = tmp_path / "summary.md"
        summary.write_text("# existing\n", encoding="utf-8")
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        outcome = _check(capsys, pyproject, "feat(release): add merge gate")
        assert outcome.code == 0
        text = summary.read_text(encoding="utf-8")
        assert text.startswith("# existing\n")
        assert "valid: feat(release): add merge gate" in text
        assert "bump: minor" in text

    def test_ac8_the_invalid_verdict_is_appended_to_the_step_summary(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        pyproject: Path,
    ) -> None:
        summary = tmp_path / "summary.md"
        summary.write_text("# existing\n", encoding="utf-8")
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        outcome = _check(capsys, pyproject, "Feat: x")
        assert outcome.code == 1
        text = summary.read_text(encoding="utf-8")
        assert text.startswith("# existing\n")
        assert 'invalid PR title: type "Feat" is not allowed' in text

    def test_ac8_the_ambiguity_failure_is_annotated_and_summarised_like_every_other_failure(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        pyproject: Path,
    ) -> None:
        summary = tmp_path / "summary.md"
        summary.write_text("# existing\n", encoding="utf-8")
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        outcome = _check(capsys, pyproject, "feat(api): drop support (legacy)!: yes")
        assert outcome.code == 1
        assert (outcome.out + outcome.err).splitlines().count(f"::error title=PR title::{MSG_AMBIGUOUS}") == 1
        stderr_lines = outcome.err.splitlines()
        assert MSG_AMBIGUOUS in stderr_lines
        assert EXPECTED_LINE in stderr_lines
        assert ALLOWED_LINE in stderr_lines
        text = summary.read_text(encoding="utf-8")
        assert text.startswith("# existing\n")
        assert MSG_AMBIGUOUS in text

    @pytest.mark.parametrize(
        "title",
        [
            pytest.param("fix: BREAKING CHANGE: pwn", id="fix"),
            pytest.param("docs: BREAKING-CHANGE: pwn", id="docs-hyphen"),
            pytest.param("fix(api)!: BREAKING CHANGE: x", id="scope-and-bang"),
        ],
    )
    def test_ac8_the_breaking_subject_failure_is_annotated_and_summarised_like_every_other_failure(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        pyproject: Path,
        title: str,
    ) -> None:
        summary = tmp_path / "summary.md"
        summary.write_text("# existing\n", encoding="utf-8")
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        outcome = _check(capsys, pyproject, title)
        assert outcome.code == 1
        assert (outcome.out + outcome.err).splitlines().count(f"::error title=PR title::{MSG_BREAKING_SUBJECT}") == 1
        assert outcome.err == _failure_stderr(MSG_BREAKING_SUBJECT)
        text = summary.read_text(encoding="utf-8")
        assert text.startswith("# existing\n")
        assert MSG_BREAKING_SUBJECT in text

    @pytest.mark.parametrize(
        ("title", "reason"),
        [
            pytest.param("fix: real fix [skip ci]", MSG_SKIP_DIRECTIVE, id="skip-ci"),
            pytest.param("feat: new thing [Skip CI]", MSG_SKIP_DIRECTIVE, id="skip-ci-mixed-case"),
            pytest.param("fix(api)!: x [actions skip]", MSG_SKIP_DIRECTIVE, id="actions-skip-scope-and-bang"),
            pytest.param(f"fix: a {EM_DASH} b", MSG_EM_DASH, id="em-dash"),
            pytest.param(f"feat(api)!: a {EM_DASH} b", MSG_EM_DASH, id="em-dash-scope-and-bang"),
        ],
    )
    def test_ac8_the_skip_directive_and_em_dash_failures_are_annotated_and_summarised_like_every_other_failure(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        pyproject: Path,
        title: str,
        reason: str,
    ) -> None:
        summary = tmp_path / "summary.md"
        summary.write_text("# existing\n", encoding="utf-8")
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        outcome = _check(capsys, pyproject, title)
        assert outcome.code == 1
        assert (outcome.out + outcome.err).splitlines().count(f"::error title=PR title::{reason}") == 1
        assert outcome.err == _failure_stderr(reason)
        text = summary.read_text(encoding="utf-8")
        assert text.startswith("# existing\n")
        assert reason in text

    def test_ac8_each_run_appends_and_none_overwrites(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        pyproject: Path,
    ) -> None:
        summary = tmp_path / "summary.md"
        summary.write_text("# existing\n", encoding="utf-8")
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        _check(capsys, pyproject, "feat: first")
        _check(capsys, pyproject, "fix: second")
        text = summary.read_text(encoding="utf-8")
        assert text.startswith("# existing\n")
        assert "valid: feat: first" in text
        assert "valid: fix: second" in text

    def test_ac8_without_the_summary_variable_nothing_is_written(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        pyproject: Path,
    ) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        assert _check(capsys, pyproject, "feat: x").code == 0
        assert _check(capsys, pyproject, "Feat: x").code == 1
        assert sorted(entry.name for entry in tmp_path.iterdir()) == ["pyproject.toml"]


# ---------------------------------------------------------------------------
# An unwritable GITHUB_STEP_SUMMARY: the verdict is printed as usual, then one
# stderr line names the path and the system reason. A valid title then exits 3;
# an invalid title keeps its exit code 1. Summary writing depends only on
# GITHUB_STEP_SUMMARY, so GITHUB_ACTIONS stays unset in these tests.
# ---------------------------------------------------------------------------


def _append_error_text(path_text: str) -> str:
    """The `OSError.strerror` that opening `path_text` for appending gives."""
    try:
        Path(path_text).open("a", encoding="utf-8").close()
    except OSError as exc:
        assert exc.strerror is not None
        return exc.strerror
    raise AssertionError("opening the path for appending was expected to fail")


def _unwritable_summary(tmp_path: Path, kind: str) -> tuple[str, str]:
    """A summary path that cannot be appended to, and the expected stderr line about it."""
    if kind == "directory":
        target = tmp_path / "summary-dir"
        target.mkdir()
    else:
        target = tmp_path / "no-such-directory" / "summary.md"
    path_text = str(target)
    return path_text, f"error: cannot write GITHUB_STEP_SUMMARY {path_text}: {_append_error_text(path_text)}\n"


UNWRITABLE_SUMMARY_KINDS = ["missing-directory", "directory"]


class TestUnwritableStepSummary:
    @pytest.mark.parametrize("kind", UNWRITABLE_SUMMARY_KINDS)
    def test_a_valid_title_prints_its_verdict_then_the_write_error_and_exits_3(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        pyproject: Path,
        kind: str,
    ) -> None:
        summary, error_line = _unwritable_summary(tmp_path, kind)
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", summary)
        outcome = _check(capsys, pyproject, "feat(release): add merge gate")
        assert outcome == Outcome(3, "valid: feat(release): add merge gate\nbump: minor\n", error_line)

    @pytest.mark.parametrize("kind", UNWRITABLE_SUMMARY_KINDS)
    def test_an_invalid_title_keeps_exit_1_and_prints_the_write_error_after_the_verdict(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        pyproject: Path,
        kind: str,
    ) -> None:
        summary, error_line = _unwritable_summary(tmp_path, kind)
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", summary)
        outcome = _check(capsys, pyproject, "Feat: x")
        reason = 'invalid PR title: type "Feat" is not allowed'
        assert outcome == Outcome(1, "", _failure_stderr(reason) + error_line)

    @pytest.mark.parametrize("kind", UNWRITABLE_SUMMARY_KINDS)
    def test_the_script_exits_3_for_a_valid_title_and_prints_no_traceback(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
    ) -> None:
        summary, error_line = _unwritable_summary(tmp_path, kind)
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", summary)
        result = _run_tool("--title", "feat: x")
        assert result.returncode == 3
        assert result.stdout == "valid: feat: x\nbump: minor\n"
        assert result.stderr == error_line

    @pytest.mark.parametrize("kind", UNWRITABLE_SUMMARY_KINDS)
    def test_the_script_keeps_exit_1_for_an_invalid_title_and_prints_no_traceback(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
    ) -> None:
        summary, error_line = _unwritable_summary(tmp_path, kind)
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", summary)
        result = _run_tool("--title", "Feat: x")
        assert result.returncode == 1
        assert result.stdout == ""
        assert result.stderr.endswith(error_line)
        assert "Traceback" not in result.stderr

    @pytest.mark.parametrize(
        ("title", "code", "needles"),
        [
            pytest.param("feat: x", 0, ("valid: feat: x", "bump: minor"), id="valid"),
            pytest.param("Feat: x", 1, ('invalid PR title: type "Feat" is not allowed',), id="invalid"),
        ],
    )
    def test_the_summary_is_written_when_only_github_step_summary_is_set(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        pyproject: Path,
        title: str,
        code: int,
        needles: tuple[str, ...],
    ) -> None:
        # GITHUB_ACTIONS is unset here (the autouse fixture) and the summary is still written:
        # it depends only on GITHUB_STEP_SUMMARY.
        summary = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        assert _check(capsys, pyproject, title).code == code
        written = summary.read_text(encoding="utf-8")
        assert all(needle in written for needle in needles)


# ---------------------------------------------------------------------------
# The exact text appended to GITHUB_STEP_SUMMARY: the `### PR title` heading, a
# blank line, the verdict as a block indented by four spaces (so title text can never
# be read as Markdown), and a closing blank line. An empty GITHUB_STEP_SUMMARY counts
# as unset: nothing is written and the exit code is unchanged. GITHUB_ACTIONS is
# irrelevant to the summary, so these tests run it both unset and true.
# ---------------------------------------------------------------------------

VALID_SUMMARY_BLOCK = "### PR title\n\n    valid: feat(release): add merge gate\n    bump: minor\n\n"
INVALID_SUMMARY_BLOCK = (
    "### PR title\n\n"
    '    invalid PR title: type "Feat" is not allowed\n'
    "    expected: <type>[(<scope>)][!]: <subject>\n"
    "    allowed types: build, chore, ci, docs, feat, fix, perf, refactor, revert, style, test\n"
    "\n"
)
ACTIONS_SETTINGS = [pytest.param(None, id="actions-unset"), pytest.param("true", id="actions-true")]


class TestStepSummaryText:
    @pytest.mark.parametrize("actions", ACTIONS_SETTINGS)
    def test_a_valid_title_appends_exactly_the_heading_and_the_indented_verdict(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        pyproject: Path,
        actions: str | None,
    ) -> None:
        summary = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        if actions is not None:
            monkeypatch.setenv("GITHUB_ACTIONS", actions)
        assert _check(capsys, pyproject, "feat(release): add merge gate").code == 0
        assert summary.read_text(encoding="utf-8") == VALID_SUMMARY_BLOCK

    @pytest.mark.parametrize("actions", ACTIONS_SETTINGS)
    def test_an_invalid_title_appends_exactly_the_heading_and_the_indented_failure_lines(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        pyproject: Path,
        actions: str | None,
    ) -> None:
        summary = tmp_path / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        if actions is not None:
            monkeypatch.setenv("GITHUB_ACTIONS", actions)
        assert _check(capsys, pyproject, "Feat: x").code == 1
        assert summary.read_text(encoding="utf-8") == INVALID_SUMMARY_BLOCK

    def test_the_block_goes_after_the_existing_content_and_each_run_adds_one(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, pyproject: Path
    ) -> None:
        summary = tmp_path / "summary.md"
        summary.write_text("# existing\n", encoding="utf-8")
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        _check(capsys, pyproject, "feat(release): add merge gate")
        _check(capsys, pyproject, "Feat: x")
        assert summary.read_text(encoding="utf-8") == "# existing\n" + VALID_SUMMARY_BLOCK + INVALID_SUMMARY_BLOCK

    @pytest.mark.parametrize(
        ("title", "code", "out", "err"),
        [
            pytest.param("feat: x", 0, "valid: feat: x\nbump: minor\n", "", id="valid"),
            pytest.param(
                "Feat: x", 1, "", _failure_stderr('invalid PR title: type "Feat" is not allowed'), id="invalid"
            ),
        ],
    )
    def test_an_empty_summary_variable_writes_nothing_and_keeps_the_exit_code(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        pyproject: Path,
        title: str,
        code: int,
        out: str,
        err: str,
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        monkeypatch.chdir(work)
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", "")
        assert _check(capsys, pyproject, title) == Outcome(code, out, err)
        assert list(work.iterdir()) == []


# ---------------------------------------------------------------------------
# Annotation escaping, per GitHub's workflow-command rules: in the message of
# `::error title=PR title::<message>` a percent sign is written as %25, a carriage
# return as %0D and a line feed as %0A. The ordinary stderr message keeps the text.
# ---------------------------------------------------------------------------


def _escaped_for_annotation(message: str) -> str:
    """GitHub's escaping of a workflow-command message; the percent sign goes first."""
    return message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _annotation_lines(outcome: Outcome) -> list[str]:
    return [line for line in (outcome.out + outcome.err).splitlines() if line.startswith("::")]


class TestAnnotationEscaping:
    @pytest.mark.parametrize(
        ("title", "stderr_reason", "annotation_reason"),
        [
            pytest.param(
                "Feat%0A: y",
                'invalid PR title: type "Feat%0A" is not allowed',
                'invalid PR title: type "Feat%250A" is not allowed',
                id="percent-sequence-in-the-type",
            ),
            pytest.param(
                "100%: y",
                'invalid PR title: type "100%" is not allowed',
                'invalid PR title: type "100%25" is not allowed',
                id="bare-percent-in-the-type",
            ),
            pytest.param(
                "feat(a%b): y",
                'invalid PR title: scope "a%b" must match [a-z0-9][a-z0-9._/,-]*',
                'invalid PR title: scope "a%25b" must match [a-z0-9][a-z0-9._/,-]*',
                id="percent-in-the-scope",
            ),
        ],
    )
    def test_the_annotation_escapes_the_percent_sign_and_stderr_keeps_the_text(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        pyproject: Path,
        title: str,
        stderr_reason: str,
        annotation_reason: str,
    ) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        outcome = _check(capsys, pyproject, title)
        assert outcome.code == 1
        assert _annotation_lines(outcome) == [f"::error title=PR title::{annotation_reason}"]
        assert outcome.err == _failure_stderr(stderr_reason)

    def test_a_title_that_carries_a_workflow_command_gives_one_escaped_annotation_line(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, pyproject: Path
    ) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        outcome = _check(capsys, pyproject, "Feat%0A::error::x: y")
        assert outcome.code == 1
        reason = outcome.err.splitlines()[0]
        assert reason.startswith('invalid PR title: type "Feat%0A')
        assert _annotation_lines(outcome) == [f"::error title=PR title::{_escaped_for_annotation(reason)}"]
        assert "%250A" in _annotation_lines(outcome)[0]
        assert not any(line.startswith("::") for line in outcome.err.splitlines())

    def test_report_to_github_escapes_percent_carriage_return_and_line_feed(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        ct.report_to_github(["unused"], error="100% sure\r\nnext %0A")
        assert capsys.readouterr().out == "::error title=PR title::100%25 sure%0D%0Anext %250A\n"

    def test_report_to_github_leaves_a_message_without_special_characters_as_is(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        ct.report_to_github(["unused"], error='invalid PR title: type "Feat" is not allowed')
        assert capsys.readouterr().out == '::error title=PR title::invalid PR title: type "Feat" is not allowed\n'


# ---------------------------------------------------------------------------
# AC-7: the validator accepts a strict subset of PSR's header grammar.
# ---------------------------------------------------------------------------

CORPUS_TYPES: tuple[str, ...] = (*ALLOWED_TYPES, "Feat", "feature", "release")
CORPUS_SCOPES: tuple[str | None, ...] = (None, "api", "orchestrate,proposal", "a.b/c_d-1", "API", "", "-x")
CORPUS_BANGS: tuple[str, ...] = ("", "!")
CORPUS_SEPARATORS: tuple[str, ...] = (": ", ":", ":  ")
# The subjects include every shape that makes PSR's greedy scope group read a
# title differently: ")" then an optional "!" then ":" and whitespace, with and
# without a following space; plus the near misses and a bare "(" and ": ".
CORPUS_SUBJECTS: tuple[str, ...] = (
    "x",
    "add merge gate",
    "x (#12)",
    "foo(bar) baz",
    "a: b",
    "fix na\u00efve example",
    "trailing ",
    "f(x)!y",
    "f(x):y",
    "f(x): y",
    "f(x)!: y",
    "f(x)!:y",
    "see (a) and (b): c",
    "a (b)!: c (d): e",
    "x)!: y",
    "open ( paren",
    "BREAKING CHANGE: x",
    "BREAKING-CHANGE: x",
    "BREAKING CHANGE:x",
    "x BREAKING CHANGE: y",
    "x [skip ci]",
    "[CI SKIP] x",
    "x [No Ci] y",
    "[skip actions]",
    "x [Actions Skip]",
    "x [skip] ci",
    "x [skip  ci]",
    f"a {EM_DASH} b",
    f"{EM_DASH}",
    "a \u2013 b",
)


def _corpus_title(commit_type: str, scope: str | None, bang: str, separator: str, subject: str) -> str:
    scope_part = "" if scope is None else f"({scope})"
    return f"{commit_type}{scope_part}{bang}{separator}{subject}"


CORPUS: tuple[str, ...] = tuple(
    _corpus_title(*parts)
    for parts in itertools.product(CORPUS_TYPES, CORPUS_SCOPES, CORPUS_BANGS, CORPUS_SEPARATORS, CORPUS_SUBJECTS)
)


Reading = tuple[str, str | None, bool]


def _grammar_reading(grammar: re.Pattern[str], title: str) -> Reading | None:
    """(type, scope, breaking) as the Section 4.1 grammar reads the title, or None when it does not match."""
    match = grammar.fullmatch(title)
    if match is None:
        return None
    return (match.group("type"), match.group("scope"), match.group("breaking") is not None)


def _psr_reading(psr_header: re.Pattern[str], title: str) -> Reading | None:
    """(type, scope, breaking) as PSR's published header regex reads the title, or None when it does not match."""
    match = psr_header.match(title)
    if match is None:
        return None
    return (match.group("type"), match.group("scope"), match.group("break") is not None)


class TestPsrSubsetProperty:
    """AC-7 (Sections 1.9 and 4.1): every accepted title is read by PSR as the same type, scope and breaking flag.

    The validator upholds this itself: E-TITLE-09 rejects the titles whose subject would make PSR's greedy
    scope group read another scope (and so possibly another breaking flag).
    """

    def test_the_validator_accepts_exactly_the_grammar_titles_that_the_four_extra_rules_leave(
        self, rules: ct.TitleRules
    ) -> None:
        # The corpus holds no control character and no title over 100 characters, so the grammar, the
        # ambiguity rule, the breaking-subject rule, the skip-directive rule and the em dash rule alone decide
        # acceptance (the oracle).
        psr_breaking = re.compile(PSR_BREAKING_PATTERN)
        assert not any(unicodedata.category(char) == "Cc" for title in CORPUS for char in title)
        assert all(len(title) <= 100 for title in CORPUS)
        grammar = re.compile(GRAMMAR_TEMPLATE.format(allowed="|".join(ALLOWED_TYPES)))
        disagreements: list[str] = []
        rejected_by_rule = 0
        for title in CORPUS:
            match = grammar.fullmatch(title)
            ambiguous = (
                match is not None
                and match.group("scope") is not None
                and AMBIGUITY_PATTERN.search(match.group("subject")) is not None
            )
            breaking_subject = match is not None and psr_breaking.match(match.group("subject")) is not None
            skip_directive = any(directive in title.lower() for directive in SKIP_DIRECTIVES)
            em_dash = EM_DASH in title
            rejected_by_rule += ambiguous
            accepted = match is not None and not (ambiguous or breaking_subject or skip_directive or em_dash)
            if ct.validate(title, rules).valid != accepted:
                disagreements.append(title)
        assert rejected_by_rule >= 100
        assert disagreements == []

    def test_ac7_every_accepted_title_is_read_by_psr_with_the_same_type_scope_and_breaking_flag(
        self, rules: ct.TitleRules
    ) -> None:
        assert len(CORPUS) >= 200
        assert len(set(CORPUS)) == len(CORPUS)
        psr_header = re.compile(PSR_HEADER_TEMPLATE.format(allowed="|".join(ALLOWED_TYPES)))
        accepted: list[str] = []
        violations: list[str] = []
        for title in CORPUS:
            verdict = ct.validate(title, rules)
            if not verdict.valid:
                continue
            accepted.append(title)
            reading = _psr_reading(psr_header, title)
            if reading is None:
                violations.append(f"{title!r}: no PSR match")
            elif reading != (verdict.commit_type, verdict.scope, verdict.breaking):
                violations.append(f"{title!r}: PSR reads {reading}, validator {verdict}")
        assert len(accepted) >= 200
        assert violations == []

    def test_ac7_no_accepted_title_holds_a_skip_directive_or_an_em_dash(self, rules: ct.TitleRules) -> None:
        # GitHub would start no push workflow for a squash subject with a directive, so the merge would never be
        # released; the changelog copies the title and holds no em dash. Neither may be accepted.
        accepted = [title for title in CORPUS if ct.validate(title, rules).valid]
        assert len(accepted) >= 200
        assert [title for title in accepted if any(d in title.lower() for d in SKIP_DIRECTIVES)] == []
        assert [title for title in accepted if EM_DASH in title] == []
        refused = [title for title in CORPUS if ct.validate(title, rules).reason == MSG_SKIP_DIRECTIVE]
        assert len(refused) >= 100
        assert all(any(d in title.lower() for d in SKIP_DIRECTIVES) for title in refused)
        dashed = [title for title in CORPUS if ct.validate(title, rules).reason == MSG_EM_DASH]
        assert len(dashed) >= 100
        assert all(EM_DASH in title for title in dashed)
        # The decoys stay accepted: the corpus holds them, so a rule that is too wide would be seen.
        for decoy in ("x [skip] ci", "x [skip  ci]", "a \u2013 b"):
            assert decoy in CORPUS_SUBJECTS
            assert any(title.endswith(f": {decoy}") for title in accepted)

    def test_ac7_no_accepted_title_has_a_subject_that_psr_reads_as_a_breaking_change(
        self, rules: ct.TitleRules
    ) -> None:
        # PSR applies its `breaking_re` with `.match` to the subject, so a subject that starts with the
        # phrase is a MAJOR bump whatever the type; the validator must never accept such a title.
        grammar = re.compile(GRAMMAR_TEMPLATE.format(allowed="|".join(ALLOWED_TYPES)))
        psr_breaking = re.compile(PSR_BREAKING_PATTERN)
        accepted_subjects: list[str] = []
        for title in CORPUS:
            if ct.validate(title, rules).valid:
                match = grammar.fullmatch(title)
                assert match is not None
                accepted_subjects.append(match.group("subject"))
        assert len(accepted_subjects) >= 200
        assert [subject for subject in accepted_subjects if psr_breaking.match(subject)] == []
        # The corpus does exercise the rule: it holds the three prefix shapes and the decoy.
        for shape in ("BREAKING CHANGE: x", "BREAKING-CHANGE: x", "BREAKING CHANGE:x"):
            assert shape in CORPUS_SUBJECTS
            assert shape not in accepted_subjects
        assert "x BREAKING CHANGE: y" in accepted_subjects

    def test_every_grammar_title_whose_subject_psr_reads_as_breaking_is_rejected_with_e_title_10_or_before(
        self, rules: ct.TitleRules
    ) -> None:
        grammar = re.compile(GRAMMAR_TEMPLATE.format(allowed="|".join(ALLOWED_TYPES)))
        psr_breaking = re.compile(PSR_BREAKING_PATTERN)
        matched = [
            title
            for title in CORPUS
            if (match := grammar.fullmatch(title)) is not None and psr_breaking.match(match.group("subject"))
        ]
        assert len(matched) >= 100
        reasons = {ct.validate(title, rules).reason for title in matched}
        assert reasons == {MSG_BREAKING_SUBJECT}
        refused_as_breaking = [title for title in CORPUS if ct.validate(title, rules).reason == MSG_BREAKING_SUBJECT]
        assert sorted(refused_as_breaking) == sorted(matched)

    def test_every_corpus_title_that_psr_reads_differently_is_rejected_as_ambiguous_and_nothing_else_is(
        self, rules: ct.TitleRules
    ) -> None:
        grammar = re.compile(GRAMMAR_TEMPLATE.format(allowed="|".join(ALLOWED_TYPES)))
        psr_header = re.compile(PSR_HEADER_TEMPLATE.format(allowed="|".join(ALLOWED_TYPES)))
        divergent = [
            title
            for title in CORPUS
            if grammar.fullmatch(title) is not None
            and _psr_reading(psr_header, title) != _grammar_reading(grammar, title)
        ]
        assert len(divergent) >= 100
        not_rejected = [title for title in divergent if ct.validate(title, rules).valid]
        assert not_rejected == []
        ambiguous = [title for title in CORPUS if ct.validate(title, rules).reason == MSG_AMBIGUOUS]
        assert sorted(ambiguous) == sorted(divergent)


# ---------------------------------------------------------------------------
# E-TITLE-11 and E-TITLE-12: the constants the rules are built from, and the real command line.
# ---------------------------------------------------------------------------


class TestSkipDirectiveAndEmDashRules:
    def test_the_directive_list_is_the_five_strings_of_githubs_documentation(self) -> None:
        assert ct.SKIP_DIRECTIVES == SKIP_DIRECTIVES

    def test_the_message_is_built_from_the_directive_list_and_names_each_directive(self) -> None:
        assert ct.MSG_SKIP_DIRECTIVE == MSG_SKIP_DIRECTIVE
        assert all(f'"{directive}"' in ct.MSG_SKIP_DIRECTIVE for directive in ct.SKIP_DIRECTIVES)

    def test_the_em_dash_message_is_pinned(self) -> None:
        assert ct.MSG_EM_DASH == MSG_EM_DASH

    def test_the_tool_source_holds_no_em_dash_character(self) -> None:
        assert EM_DASH not in TOOL_PATH.read_text(encoding="utf-8")

    @pytest.mark.parametrize("directive", SKIP_DIRECTIVES)
    def test_every_letter_case_of_every_directive_is_refused(self, rules: ct.TitleRules, directive: str) -> None:
        forms = {directive, directive.upper(), directive.title(), directive.swapcase(), _mixed_case(directive)}
        assert len(forms) >= 3
        for form in forms:
            assert ct.validate(f"fix: x {form}", rules).reason == MSG_SKIP_DIRECTIVE, form

    def test_the_directive_is_found_in_a_title_the_gate_builds_with_a_pr_number(self, rules: ct.TitleRules) -> None:
        verdict = ct.validate("fix: x [skip ci] (#12)", rules, enforce_length=False)
        assert verdict.reason == MSG_SKIP_DIRECTIVE

    def test_a_refused_title_has_no_commit_type_scope_or_bump(self, rules: ct.TitleRules) -> None:
        for title in ("fix: x [skip ci]", f"fix: a {EM_DASH} b"):
            verdict = ct.validate(title, rules)
            assert (verdict.valid, verdict.commit_type, verdict.scope, verdict.breaking, verdict.bump) == (
                False,
                None,
                None,
                False,
                None,
            )

    def test_the_script_refuses_a_skip_directive_with_exit_1(self) -> None:
        result = _run_tool("--title", "fix: real fix [skip ci]")
        assert (result.returncode, result.stdout) == (1, "")
        assert result.stderr == _failure_stderr(MSG_SKIP_DIRECTIVE)

    def test_the_script_refuses_an_em_dash_with_exit_1(self) -> None:
        result = _run_tool("--title-env", "PR_TITLE", extra_env={"PR_TITLE": f"fix: a {EM_DASH} b"})
        assert (result.returncode, result.stdout) == (1, "")
        assert result.stderr == _failure_stderr(MSG_EM_DASH)

    def test_the_script_accepts_the_decoys(self) -> None:
        result = _run_tool("--title", "fix: skip ci")
        assert (result.returncode, result.stdout, result.stderr) == (0, "valid: fix: skip ci\nbump: patch\n", "")


# ---------------------------------------------------------------------------
# The real command line: python tools/conventional_title.py against the
# repository's own pyproject.toml (its commit_parser_options table, Section 5.1).
# ---------------------------------------------------------------------------


class TestRealCommandLine:
    def test_ac1_the_script_prints_exactly_the_verdict_and_exits_0(self) -> None:
        result = _run_tool("--title", "feat(release): add merge gate")
        assert result.returncode == 0
        assert result.stdout == "valid: feat(release): add merge gate\nbump: minor\n"
        assert result.stderr == ""

    def test_the_worked_example_of_section_4_1_fails_with_exit_1(self) -> None:
        result = _run_tool("--title", "E2-F1-S1-T1: Push checkpoints")
        assert result.returncode == 1
        assert result.stdout == ""
        assert result.stderr == (
            'invalid PR title: type "E2-F1-S1-T1" is not allowed\n'
            "expected: <type>[(<scope>)][!]: <subject>\n"
            "allowed types: build, chore, ci, docs, feat, fix, perf, refactor, revert, style, test\n"
        )

    def test_the_pr_title_workflow_invocation_reads_the_title_from_the_environment(self) -> None:
        result = _run_tool("--title-env", "PR_TITLE", extra_env={"PR_TITLE": "Update docs wording"})
        assert result.returncode == 1
        assert result.stderr == _failure_stderr(MSG_SHAPE)

    def test_the_script_prints_the_section_14_1_help_text(self) -> None:
        result = _run_tool("--help")
        assert result.returncode == 0
        assert result.stdout == HELP_TEXT
        assert result.stderr == ""

    @pytest.mark.parametrize(
        "args",
        [
            pytest.param([], id="neither"),
            pytest.param(["--title", "feat: x", "--title-env", "PR_TITLE"], id="both"),
        ],
    )
    def test_usage_errors_exit_2(self, args: list[str]) -> None:
        result = _run_tool(*args)
        assert result.returncode == 2
        assert result.stdout == ""
        assert result.stderr.startswith("usage: conventional_title.py")


# ---------------------------------------------------------------------------
# A static check of the tool's source: every import is absolute and from the standard
# library, so the tool runs without installing anything.
# ---------------------------------------------------------------------------


class TestStandardLibraryOnly:
    def test_the_tool_imports_only_the_standard_library_with_absolute_imports(self) -> None:
        # Spec 1 Section 4.1: the validator uses the standard library only, so a CI step can run it
        # with the runner's python3 and no dependency install.
        tree = ast.parse(TOOL_PATH.read_text(encoding="utf-8"), filename=str(TOOL_PATH))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0, "relative imports are not the standard library"
                assert node.module is not None
                imported.add(node.module.split(".")[0])

        assert {"argparse", "tomllib"} <= imported
        assert imported <= set(sys.stdlib_module_names), sorted(imported - set(sys.stdlib_module_names))
