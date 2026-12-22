"""Unit tests for `tools.python_versions`.

Covers spec 1 Section 4.5 (AC-71, AC-73): the pure parser
`parse_python_versions` (pyproject.toml text in, sorted list of "3.N" strings
out, or a typed `PythonVersionsError` whose text is the stderr line; a caller
such as the merge gate (`release_ops.py merge`) calls it on the PR head's pyproject.toml, so
no temporary file is needed), and `main()`'s two output formats (`json` prints
the sorted list with no spaces, `lowest` prints its first entry).

Each of the six validation messages (unreadable, unparsable, no 3.N
classifiers, a gap in the minor versions, a requires-python that is not
">=3.N", a lowest classifier that differs from the floor) is asserted byte for
byte on the pure function, and on `main()` for both output formats with an
empty stdout and exit status 1. Usage errors exit 2. One group of tests runs
`python tools/python_versions.py` as a real subprocess to prove the
`if __name__ == "__main__"` entry point.

A minor number counts only with 1 to 3 digits and no leading zero, so an
absurdly long classifier such as "3." plus 5000 digits is ignored rather than
raising. TOML that exceeds the parser's own limits (nesting past the recursion
limit, an integer past the 4300-digit limit) gives the "cannot parse" line,
never a traceback. The requires-python text in the fifth message is untrusted,
so it is rendered as an escaped JSON string and can never start a second line
(a workflow command such as "::warning::" must not reach the log).
`TestStandardLibraryOnly` checks statically (an AST walk) that the tool imports
only the standard library.

Every expectation is derived from a tmp_path fixture built here. The
repository's own supported list is never hard-coded (spec 3 adds 3.15 later);
the real pyproject.toml is checked for structure only.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest
import python_versions as pv

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOL_PATH = REPO_ROOT / "tools" / "python_versions.py"
REAL_PYPROJECT = REPO_ROOT / "pyproject.toml"

SUBPROCESS_TIMEOUT_SECONDS = 60
VERSION_PREFIX = "Programming Language :: Python :: "
FORMATS: tuple[str, ...] = ("json", "lowest")
SOURCES: tuple[str, ...] = ("pyproject.toml", "pyproject.toml at 1a2b3c4")

# Minor-version sets that pass validation. Each one stands on its own: a single
# version is contiguous, classifier order does not matter, and the order is
# numeric (3.9 sorts before 3.10), not lexicographic.
VALID_MINORS: tuple[tuple[int, ...], ...] = (
    (12,),
    (11, 12, 13),
    (14, 12, 13),
    (10, 11, 9),
    (7, 8, 9, 10, 11, 12),
    (99, 100, 101),
)

# Minor numbers that never count as a supported version: more than three digits
# (the last one is past the 4300-digit limit of int()) or a leading zero. A
# minor counts only with 1 to 3 digits and no leading zero.
IGNORED_MINORS: dict[str, str] = {
    "four-digits": "1000",
    "leading-zero": "012",
    "thousands-of-digits": "9" * 5000,
}

# Minor-version sets, each with the list that must come out. CPython iterates a
# set of small integers by hash slot, so list({8, 6, 7}) is [8, 6, 7] and a run
# that straddles a multiple of the table size (8, then 32) comes out rotated:
# an implementation that does not sort shows up here. 12 to 14 never does, which
# is why the sets below start lower or higher.
SET_ORDER_CASES: tuple[tuple[tuple[int, ...], list[str]], ...] = (
    ((8, 6, 7), ["3.6", "3.7", "3.8"]),
    ((6, 7, 8), ["3.6", "3.7", "3.8"]),
    ((17, 15, 16), ["3.15", "3.16", "3.17"]),
    ((7, 8, 6, 5), ["3.5", "3.6", "3.7", "3.8"]),
    (
        (30, 32, 26, 28, 25, 31, 27, 29),
        ["3.25", "3.26", "3.27", "3.28", "3.29", "3.30", "3.31", "3.32"],
    ),
)

# TOML that is valid but exceeds a limit of the parser itself. The recursion
# limit is 1000 frames; arrays cost 2 frames per level and inline tables 3, so
# tomllib fails from about 500 and 340 levels in a fresh interpreter (sooner
# under pytest), and the sizes below keep a 20% margin. int() refuses a digit
# string longer than 4300, so the smallest failing integer has 4301 digits.
NESTED_ARRAY_LEVELS = 600
NESTED_INLINE_TABLE_LEVELS = 400
INTEGER_DIGITS = 4301
BEYOND_PARSER_LIMITS: dict[str, str] = {
    "nested-arrays": "x = " + "[" * NESTED_ARRAY_LEVELS + "]" * NESTED_ARRAY_LEVELS + "\n",
    "nested-inline-tables": (
        "x = " + "{a=" * NESTED_INLINE_TABLE_LEVELS + "1" + "}" * NESTED_INLINE_TABLE_LEVELS + "\n"
    ),
    "huge-integer": "x = 1" + "0" * (INTEGER_DIGITS - 1) + "\n",
}

# requires-python values that hold a line break followed by a workflow command.
UNTRUSTED_LINE_BREAKS: dict[str, str] = {
    "newline": "x\n::warning::INJECT",
    "carriage-return": "x\r::error::INJECT",
    "carriage-return-newline": "x\r\n::notice::INJECT",
}

# Classifier lists in which a version is repeated; each is listed once.
REPEATED_MINORS: tuple[tuple[int, ...], ...] = ((12, 12, 13), (13, 12, 13, 12), (12, 12, 12))

# TOML that tomllib rejects: the table header is never closed.
UNPARSABLE_TEXT = '[project\nname = "fixture"\n'

# Valid TOML syntax except that 0xff and 0xfe never occur in UTF-8.
NON_UTF8_BYTES = b'[project]\nname = "\xff\xfe"\n'


def _classifier_array(minors: Sequence[int]) -> str:
    """Render a TOML array with a 3.N classifier per minor, in the order given.

    The noise classifiers (license, bare 3, "3 :: Only", an implementation, a
    Python 2 entry, a topic) must never count as supported versions.
    """
    classifiers = [
        "License :: OSI Approved :: Apache Software License",
        f"{VERSION_PREFIX}3",
        f"{VERSION_PREFIX}3 :: Only",
        *(f"{VERSION_PREFIX}3.{minor}" for minor in minors),
        f"{VERSION_PREFIX}Implementation :: CPython",
        f"{VERSION_PREFIX}2.7",
        "Topic :: Software Development",
    ]
    rendered = "\n".join(f'    "{item}",' for item in classifiers)
    return f"[\n{rendered}\n]"


def _project_text(*lines: str) -> str:
    """Render a pyproject.toml whose [project] table holds the name, the version and `lines`."""
    return "\n".join(["[project]", 'name = "fixture"', 'version = "0.0.0"', *lines]) + "\n"


def _pyproject(minors: Sequence[int], requires_python: str) -> str:
    """Render a well-formed pyproject.toml: a 3.N classifier per minor and a string requires-python."""
    return _project_text(f'requires-python = "{requires_python}"', f"classifiers = {_classifier_array(minors)}")


def _with_ignored_minor(digits: str) -> str:
    """Valid 3.12 and 3.13 classifiers with a `3.<digits>` classifier between them."""
    items = [f"{VERSION_PREFIX}3.12", f"{VERSION_PREFIX}3.{digits}", f"{VERSION_PREFIX}3.13"]
    literal = "[" + ", ".join(f'"{item}"' for item in items) + "]"
    return _project_text('requires-python = ">=3.12"', f"classifiers = {literal}")


def _render(message: str, source: str) -> str:
    """Fill the `{source}` placeholder (str.format would trip on the braces some messages carry)."""
    return message.replace("{source}", source)


def _floor(minors: Sequence[int]) -> str:
    """The requires-python value that agrees with the lowest minor."""
    return f">=3.{min(minors)}"


def _versions(minors: Sequence[int]) -> list[str]:
    """The list `parse_python_versions` must return for these minors."""
    return [f"3.{minor}" for minor in sorted(minors)]


def _compact(versions: Sequence[str]) -> str:
    """The `--format json` rendering: no spaces after the separators."""
    return json.dumps(list(versions), separators=(",", ":"))


def _write(directory: Path, text: str, name: str = "pyproject.toml") -> Path:
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


def _minors_id(minors: Sequence[int]) -> str:
    return "-".join(str(minor) for minor in minors)


def _toml_reason(text: str) -> str:
    """The reason tomllib itself gives for rejecting `text`."""
    with pytest.raises(tomllib.TOMLDecodeError) as info:
        tomllib.loads(text)
    return str(info.value)


def _os_reason(path: Path) -> str:
    """The reason the operating system gives for refusing to read `path` (`OSError.strerror`)."""
    with pytest.raises(OSError) as info:
        path.read_text(encoding="utf-8")
    reason = info.value.strerror
    assert reason
    return reason


def _decode_reason(path: Path) -> str:
    """The reason the UTF-8 decoder gives for the bytes of `path` (`UnicodeDecodeError.reason`)."""
    with pytest.raises(UnicodeDecodeError) as info:
        path.read_text(encoding="utf-8")
    return info.value.reason


def _unreadable_path(tmp_path: Path, kind: str) -> Path:
    path = tmp_path / "unreadable"
    if kind == "directory":
        path.mkdir()
    return path


# Spec 1 Section 4.5 validation messages. Only "no classifiers" (besides the
# read and parse errors) names the source, so its template carries `{source}`.
def _msg_no_classifiers() -> str:
    return 'error: no "Programming Language :: Python :: 3.N" classifiers in {source}'


def _msg_not_contiguous(versions: Sequence[str]) -> str:
    return f"error: supported versions are not contiguous: {_compact(versions)}"


def _msg_requires_python_rendered(rendered: str) -> str:
    return f'error: requires-python {rendered} is not of the form ">=3.N"'


def _msg_bad_requires_python(spec: str) -> str:
    """The fifth message: the untrusted spec is shown as a JSON string (non-ASCII kept as is)."""
    return _msg_requires_python_rendered(json.dumps(spec, ensure_ascii=False))


def _msg_lowest_mismatch(lowest: str, spec: str) -> str:
    return f'error: lowest classifier {lowest} does not match requires-python "{spec}"'


@dataclass(frozen=True)
class _InvalidCase:
    """A pyproject.toml text that fails validation, and the message it must produce."""

    case_id: str
    text: str
    message: str


def _gap_case(case_id: str, minors: Sequence[int], requires_python: str) -> _InvalidCase:
    return _InvalidCase(case_id, _pyproject(minors, requires_python), _msg_not_contiguous(_versions(minors)))


def _bad_requires_case(case_id: str, spec: str) -> _InvalidCase:
    return _InvalidCase(case_id, _pyproject((12, 13), spec), _msg_bad_requires_python(spec))


def _mismatch_case(case_id: str, minors: Sequence[int], requires_python: str) -> _InvalidCase:
    lowest = _versions(minors)[0]
    return _InvalidCase(case_id, _pyproject(minors, requires_python), _msg_lowest_mismatch(lowest, requires_python))


def _no_classifiers_case(case_id: str, text: str) -> _InvalidCase:
    """Malformed input in which no usable 3.N classifier can be found."""
    return _InvalidCase(case_id, text, _msg_no_classifiers())


def _classifiers_literal_case(case_id: str, literal: str) -> _InvalidCase:
    """A [project] table whose `classifiers` value is the raw TOML `literal`."""
    return _no_classifiers_case(case_id, _project_text('requires-python = ">=3.12"', f"classifiers = {literal}"))


def _untrusted_requires_case(case_id: str, toml_escaped: str, rendered: str) -> _InvalidCase:
    """A `requires-python` whose value holds characters that need escaping.

    `toml_escaped` is the body of a TOML basic string; `rendered` is the exact
    quoted text the message must carry, written out by hand here.
    """
    text = _project_text(f'requires-python = "{toml_escaped}"', f"classifiers = {_classifier_array((12, 13))}")
    return _InvalidCase(case_id, text, _msg_requires_python_rendered(rendered))


def _requires_literal_case(case_id: str, literal: str) -> _InvalidCase:
    """Valid classifiers with a `requires-python` that is the raw TOML `literal`, not a string.

    The message carries `str()` of the parsed value, derived here with tomllib.
    """
    text = _project_text(f"requires-python = {literal}", f"classifiers = {_classifier_array((12, 13))}")
    spec = str(tomllib.loads(text)["project"]["requires-python"])
    return _InvalidCase(case_id, text, _msg_bad_requires_python(spec))


INVALID_CASES: tuple[_InvalidCase, ...] = (
    _InvalidCase("no-classifiers", _pyproject((), ">=3.12"), _msg_no_classifiers()),
    _gap_case("gap-one-missing", (12, 14), ">=3.12"),
    _gap_case("gap-unsorted", (15, 12, 13), ">=3.12"),
    _gap_case("gap-numeric", (9, 11), ">=3.9"),
    _bad_requires_case("requires-upper-bound", ">=3.12,<4"),
    _bad_requires_case("requires-strictly-greater", ">3.12"),
    _bad_requires_case("requires-compatible-release", "~=3.12"),
    _bad_requires_case("requires-major-only", ">=3"),
    _bad_requires_case("requires-patch-level", ">=3.12.1"),
    _bad_requires_case("requires-pinned", "==3.12.*"),
    _bad_requires_case("requires-other-major", ">=4.0"),
    _bad_requires_case("requires-empty", ""),
    _mismatch_case("lowest-above-floor", (13, 14), ">=3.12"),
    _mismatch_case("lowest-below-floor", (12, 13), ">=3.13"),
    _mismatch_case("lowest-numeric", (10, 11), ">=3.9"),
    # Malformed input must give a message, never a traceback. A missing or
    # mistyped `classifiers` counts as no 3.N classifiers.
    _no_classifiers_case("empty-document", ""),
    _no_classifiers_case("no-project-table", '[tool.fixture]\nname = "fixture"\n'),
    _no_classifiers_case("project-not-a-table", "project = 3\n"),
    _no_classifiers_case("classifiers-key-absent", _project_text('requires-python = ">=3.12"')),
    _classifiers_literal_case("classifiers-string", f'"{VERSION_PREFIX}3.12"'),
    _classifiers_literal_case("classifiers-int", "12"),
    _classifiers_literal_case("classifiers-table", f'{{ "{VERSION_PREFIX}3.12" = true }}'),
    _classifiers_literal_case("classifiers-empty-list", "[]"),
    *(
        _classifiers_literal_case(f"classifier-minor-{name}", f'["{VERSION_PREFIX}3.{digits}"]')
        for name, digits in IGNORED_MINORS.items()
    ),
    _classifiers_literal_case(
        "classifiers-only-non-strings", f'[12, 3.12, true, ["{VERSION_PREFIX}3.12"], {{ a = 1 }}]'
    ),
    # A `requires-python` that is absent (the message shows an empty spec) or
    # not a string (the message shows `str()` of the value).
    _InvalidCase(
        "requires-absent",
        _project_text(f"classifiers = {_classifier_array((12, 13))}"),
        _msg_bad_requires_python(""),
    ),
    _requires_literal_case("requires-int", "3"),
    _requires_literal_case("requires-float", "3.12"),
    _requires_literal_case("requires-bool", "true"),
    _requires_literal_case("requires-list", '[">=3.12"]'),
    _requires_literal_case("requires-table", '{ min = "3.12" }'),
    # The spec is untrusted: JSON escaping keeps it on one line, so a workflow
    # command in it cannot start a line of its own.
    _untrusted_requires_case("requires-newline-workflow-command", r"x\n::warning::INJECT", r'"x\n::warning::INJECT"'),
    _untrusted_requires_case("requires-carriage-return", r"x\r::error::INJECT", r'"x\r::error::INJECT"'),
    _untrusted_requires_case("requires-double-quote", r"a\"b", r'"a\"b"'),
    _untrusted_requires_case("requires-backslash", r"a\\b", r'"a\\b"'),
    _untrusted_requires_case("requires-escape-character", r"x\u001b[31m", r'"x\u001b[31m"'),
    _untrusted_requires_case("requires-non-ascii-stays-unescaped", r"\u00e9", '"\u00e9"'),
)


def _case_id(case: _InvalidCase) -> str:
    return case.case_id


@pytest.mark.unit
class TestParsePythonVersions:
    @pytest.mark.parametrize("source", SOURCES)
    @pytest.mark.parametrize("minors", VALID_MINORS, ids=_minors_id)
    def test_returns_sorted_list_of_3n_versions(self, minors: tuple[int, ...], source: str) -> None:
        text = _pyproject(minors, _floor(minors))
        result = pv.parse_python_versions(text, source=source)
        assert result == _versions(minors)

    def test_default_source_is_pyproject_toml_and_nothing_is_read_from_disk(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        assert list(tmp_path.iterdir()) == []
        minors = (11, 12)
        assert pv.parse_python_versions(_pyproject(minors, _floor(minors))) == _versions(minors)
        with pytest.raises(pv.PythonVersionsError) as info:
            pv.parse_python_versions(_pyproject((), ">=3.12"))
        assert str(info.value) == _render(_msg_no_classifiers(), "pyproject.toml")

    @pytest.mark.parametrize("source", SOURCES)
    @pytest.mark.parametrize("case", INVALID_CASES, ids=_case_id)
    def test_raises_typed_error_carrying_the_exact_message(self, case: _InvalidCase, source: str) -> None:
        with pytest.raises(pv.PythonVersionsError) as info:
            pv.parse_python_versions(case.text, source=source)
        assert str(info.value) == _render(case.message, source)

    @pytest.mark.parametrize("source", SOURCES)
    def test_unparsable_toml_raises_typed_error_carrying_the_toml_reason(self, source: str) -> None:
        with pytest.raises(pv.PythonVersionsError) as info:
            pv.parse_python_versions(UNPARSABLE_TEXT, source=source)
        assert str(info.value) == f"error: cannot parse {source}: {_toml_reason(UNPARSABLE_TEXT)}"

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            pytest.param(
                _pyproject((), "~=3.12"),
                _render(_msg_no_classifiers(), "pyproject.toml"),
                id="no-classifiers-before-requires-python",
            ),
            pytest.param(
                _pyproject((12, 14), "~=3.12"),
                _msg_not_contiguous(["3.12", "3.14"]),
                id="gap-before-requires-python",
            ),
            pytest.param(
                _pyproject((13, 15), ">=3.12"),
                _msg_not_contiguous(["3.13", "3.15"]),
                id="gap-before-lowest-mismatch",
            ),
            pytest.param(
                _pyproject((13, 14), ">=3.12,<4"),
                _msg_bad_requires_python(">=3.12,<4"),
                id="requires-python-before-lowest-mismatch",
            ),
            pytest.param(
                _project_text(f"classifiers = {_classifier_array((12, 14))}"),
                _msg_not_contiguous(["3.12", "3.14"]),
                id="gap-before-absent-requires-python",
            ),
            pytest.param(
                _project_text("requires-python = 3", f"classifiers = {_classifier_array((12, 14))}"),
                _msg_not_contiguous(["3.12", "3.14"]),
                id="gap-before-non-string-requires-python",
            ),
        ],
    )
    def test_checks_run_in_the_order_the_spec_lists_them(self, text: str, expected: str) -> None:
        with pytest.raises(pv.PythonVersionsError) as info:
            pv.parse_python_versions(text)
        assert str(info.value) == expected

    @pytest.mark.parametrize("source", SOURCES)
    @pytest.mark.parametrize("text", BEYOND_PARSER_LIMITS.values(), ids=list(BEYOND_PARSER_LIMITS))
    def test_toml_beyond_the_parser_limits_raises_the_cannot_parse_error(self, text: str, source: str) -> None:
        with pytest.raises(pv.PythonVersionsError) as info:
            pv.parse_python_versions(text, source=source)
        message = str(info.value)
        prefix = f"error: cannot parse {source}: "
        assert message.startswith(prefix)
        assert message[len(prefix) :].strip() != ""
        assert len(message.splitlines()) == 1

    @pytest.mark.parametrize("value", UNTRUSTED_LINE_BREAKS.values(), ids=list(UNTRUSTED_LINE_BREAKS))
    def test_untrusted_requires_python_never_breaks_the_error_line(self, value: str) -> None:
        text = _project_text(f"requires-python = {json.dumps(value)}", f"classifiers = {_classifier_array((12, 13))}")
        with pytest.raises(pv.PythonVersionsError) as info:
            pv.parse_python_versions(text)
        message = str(info.value)
        assert len(message.splitlines()) == 1
        assert "\r" not in message
        assert "\n" not in message

    @pytest.mark.parametrize(("minors", "expected"), SET_ORDER_CASES, ids=[_minors_id(m) for m, _ in SET_ORDER_CASES])
    def test_the_list_is_in_numeric_order_where_set_order_is_not(
        self, minors: tuple[int, ...], expected: list[str]
    ) -> None:
        assert list(set(minors)) != sorted(minors), "a set of these minors iterates in ascending order"
        assert pv.parse_python_versions(_pyproject(minors, _floor(minors))) == expected

    @pytest.mark.parametrize("minors", REPEATED_MINORS, ids=_minors_id)
    def test_a_repeated_classifier_is_listed_once(self, minors: tuple[int, ...]) -> None:
        text = _pyproject(minors, _floor(minors))
        assert pv.parse_python_versions(text) == _versions(sorted(set(minors)))

    @pytest.mark.parametrize("digits", IGNORED_MINORS.values(), ids=list(IGNORED_MINORS))
    def test_a_minor_with_over_three_digits_or_a_leading_zero_is_ignored(self, digits: str) -> None:
        assert pv.parse_python_versions(_with_ignored_minor(digits)) == ["3.12", "3.13"]

    def test_non_string_classifier_members_are_ignored_and_string_members_still_count(self) -> None:
        text = _project_text(
            'requires-python = ">=3.12"',
            f'classifiers = [12, "{VERSION_PREFIX}3.12", 3.13, true, ["{VERSION_PREFIX}3.99"], '
            f'{{ a = 1 }}, "{VERSION_PREFIX}3.13"]',
        )
        assert pv.parse_python_versions(text) == ["3.12", "3.13"]


@pytest.mark.unit
class TestMainOutput:
    @pytest.mark.parametrize("minors", VALID_MINORS, ids=_minors_id)
    def test_json_prints_the_sorted_list_without_spaces(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], minors: tuple[int, ...]
    ) -> None:
        path = _write(tmp_path, _pyproject(minors, _floor(minors)))
        rc = pv.main(["--format", "json", "--pyproject", str(path)])
        out, err = capsys.readouterr()
        assert rc == 0
        assert out == _compact(_versions(minors)) + "\n"
        assert " " not in out
        assert json.loads(out) == _versions(minors)
        assert err == ""

    def test_json_matches_the_spec_worked_example_on_a_fixture(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # The Section 4.5 worked example, built as a fixture here. The
        # repository's own list is never asserted (spec 3 adds 3.15).
        path = _write(tmp_path, _pyproject((12, 13, 14), ">=3.12"))
        rc = pv.main(["--format", "json", "--pyproject", str(path)])
        out, err = capsys.readouterr()
        assert rc == 0
        assert out == '["3.12","3.13","3.14"]\n'
        assert err == ""

    @pytest.mark.parametrize("minors", VALID_MINORS, ids=_minors_id)
    def test_lowest_prints_the_first_entry(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], minors: tuple[int, ...]
    ) -> None:
        path = _write(tmp_path, _pyproject(minors, _floor(minors)))
        rc = pv.main(["--format", "lowest", "--pyproject", str(path)])
        out, err = capsys.readouterr()
        assert rc == 0
        assert out == _versions(minors)[0] + "\n"
        assert err == ""

    @pytest.mark.parametrize("fmt", FORMATS)
    def test_non_string_classifier_members_are_ignored(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], fmt: str
    ) -> None:
        text = _project_text(
            'requires-python = ">=3.12"',
            f'classifiers = [12, "{VERSION_PREFIX}3.12", true, "{VERSION_PREFIX}3.13", ["{VERSION_PREFIX}3.99"]]',
        )
        path = _write(tmp_path, text)
        rc = pv.main(["--format", fmt, "--pyproject", str(path)])
        out, err = capsys.readouterr()
        expected = _compact(["3.12", "3.13"]) if fmt == "json" else "3.12"
        assert rc == 0
        assert out == expected + "\n"
        assert err == ""

    @pytest.mark.parametrize(("minors", "expected"), SET_ORDER_CASES, ids=[_minors_id(m) for m, _ in SET_ORDER_CASES])
    def test_json_is_in_numeric_order_where_set_order_is_not(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], minors: tuple[int, ...], expected: list[str]
    ) -> None:
        path = _write(tmp_path, _pyproject(minors, _floor(minors)))
        rc = pv.main(["--format", "json", "--pyproject", str(path)])
        out, err = capsys.readouterr()
        assert rc == 0
        assert out == _compact(expected) + "\n"
        assert err == ""

    @pytest.mark.parametrize(("minors", "expected"), SET_ORDER_CASES, ids=[_minors_id(m) for m, _ in SET_ORDER_CASES])
    def test_lowest_is_the_numerically_lowest_where_set_order_is_not(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], minors: tuple[int, ...], expected: list[str]
    ) -> None:
        path = _write(tmp_path, _pyproject(minors, _floor(minors)))
        rc = pv.main(["--format", "lowest", "--pyproject", str(path)])
        out, err = capsys.readouterr()
        assert rc == 0
        assert out == expected[0] + "\n"
        assert err == ""

    @pytest.mark.parametrize("fmt", FORMATS)
    @pytest.mark.parametrize("minors", REPEATED_MINORS, ids=_minors_id)
    def test_a_repeated_classifier_is_listed_once(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], minors: tuple[int, ...], fmt: str
    ) -> None:
        path = _write(tmp_path, _pyproject(minors, _floor(minors)))
        rc = pv.main(["--format", fmt, "--pyproject", str(path)])
        out, err = capsys.readouterr()
        expected_versions = _versions(sorted(set(minors)))
        expected = _compact(expected_versions) if fmt == "json" else expected_versions[0]
        assert rc == 0
        assert out == expected + "\n"
        assert err == ""

    @pytest.mark.parametrize("fmt", FORMATS)
    @pytest.mark.parametrize("digits", IGNORED_MINORS.values(), ids=list(IGNORED_MINORS))
    def test_a_minor_with_over_three_digits_or_a_leading_zero_is_ignored(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], digits: str, fmt: str
    ) -> None:
        path = _write(tmp_path, _with_ignored_minor(digits))
        rc = pv.main(["--format", fmt, "--pyproject", str(path)])
        out, err = capsys.readouterr()
        expected = _compact(["3.12", "3.13"]) if fmt == "json" else "3.12"
        assert rc == 0
        assert out == expected + "\n"
        assert err == ""

    @pytest.mark.parametrize("fmt", FORMATS)
    def test_pyproject_defaults_to_the_file_in_the_working_directory(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, fmt: str
    ) -> None:
        minors = (11, 12, 13)
        _write(tmp_path, _pyproject(minors, _floor(minors)))
        monkeypatch.chdir(tmp_path)
        rc = pv.main(["--format", fmt])
        out, err = capsys.readouterr()
        expected = _compact(_versions(minors)) if fmt == "json" else _versions(minors)[0]
        assert rc == 0
        assert out == expected + "\n"
        assert err == ""


@pytest.mark.unit
class TestMainValidationErrors:
    @pytest.mark.parametrize("fmt", FORMATS)
    @pytest.mark.parametrize("case", INVALID_CASES, ids=_case_id)
    def test_prints_the_exact_message_and_exits_1(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], case: _InvalidCase, fmt: str
    ) -> None:
        path = _write(tmp_path, case.text)
        rc = pv.main(["--format", fmt, "--pyproject", str(path)])
        out, err = capsys.readouterr()
        assert rc == 1
        assert out == ""
        assert err == _render(case.message, str(path)) + "\n"

    @pytest.mark.parametrize("fmt", FORMATS)
    def test_unparsable_toml_prints_the_toml_reason_and_exits_1(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], fmt: str
    ) -> None:
        path = _write(tmp_path, UNPARSABLE_TEXT)
        rc = pv.main(["--format", fmt, "--pyproject", str(path)])
        out, err = capsys.readouterr()
        assert rc == 1
        assert out == ""
        assert err == f"error: cannot parse {path}: {_toml_reason(UNPARSABLE_TEXT)}\n"

    @pytest.mark.parametrize("fmt", FORMATS)
    @pytest.mark.parametrize("text", BEYOND_PARSER_LIMITS.values(), ids=list(BEYOND_PARSER_LIMITS))
    def test_toml_beyond_the_parser_limits_prints_one_cannot_parse_line_and_exits_1(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str, fmt: str
    ) -> None:
        path = _write(tmp_path, text)
        rc = pv.main(["--format", fmt, "--pyproject", str(path)])
        out, err = capsys.readouterr()
        prefix = f"error: cannot parse {path}: "
        assert rc == 1
        assert out == ""
        assert err.startswith(prefix)
        assert err[len(prefix) :].strip() != ""
        assert err.endswith("\n")
        assert len(err.splitlines()) == 1
        assert "Traceback" not in err

    @pytest.mark.parametrize("fmt", FORMATS)
    @pytest.mark.parametrize("value", UNTRUSTED_LINE_BREAKS.values(), ids=list(UNTRUSTED_LINE_BREAKS))
    def test_untrusted_requires_python_never_starts_a_second_stderr_line(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], value: str, fmt: str
    ) -> None:
        text = _project_text(f"requires-python = {json.dumps(value)}", f"classifiers = {_classifier_array((12, 13))}")
        path = _write(tmp_path, text)
        rc = pv.main(["--format", fmt, "--pyproject", str(path)])
        out, err = capsys.readouterr()
        assert rc == 1
        assert out == ""
        assert err.count("\n") == 1
        assert "\r" not in err
        assert not any(line.startswith("::") for line in err.splitlines())

    @pytest.mark.parametrize("fmt", FORMATS)
    @pytest.mark.parametrize("kind", ["missing", "directory"])
    def test_unreadable_file_names_the_path_and_the_os_reason_and_exits_1(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str, fmt: str
    ) -> None:
        path = _unreadable_path(tmp_path, kind)
        reason = _os_reason(path)
        rc = pv.main(["--format", fmt, "--pyproject", str(path)])
        out, err = capsys.readouterr()
        assert rc == 1
        assert out == ""
        assert err == f"error: cannot read {path}: {reason}\n"

    @pytest.mark.parametrize("fmt", FORMATS)
    def test_non_utf8_bytes_give_the_cannot_read_line_and_exit_1(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], fmt: str
    ) -> None:
        path = tmp_path / "pyproject.toml"
        path.write_bytes(NON_UTF8_BYTES)
        reason = _decode_reason(path)
        rc = pv.main(["--format", fmt, "--pyproject", str(path)])
        out, err = capsys.readouterr()
        assert rc == 1
        assert out == ""
        assert err == f"error: cannot read {path}: {reason}\n"


@pytest.mark.unit
class TestMainUsageErrors:
    @pytest.mark.parametrize(
        ("argv", "token"),
        [
            pytest.param([], "--format", id="no-arguments"),
            pytest.param(["--format"], "--format", id="format-without-value"),
            pytest.param(["--format", "yaml"], "yaml", id="unknown-format"),
            pytest.param(["--format", "json", "--pyproject"], "--pyproject", id="pyproject-without-value"),
            pytest.param(["--format", "json", "--bogus"], "--bogus", id="unknown-option"),
            pytest.param(["--format", "json", "stray"], "stray", id="stray-positional"),
        ],
    )
    def test_exits_2_with_a_usage_message(
        self, capsys: pytest.CaptureFixture[str], argv: list[str], token: str
    ) -> None:
        with pytest.raises(SystemExit) as info:
            pv.main(argv)
        out, err = capsys.readouterr()
        assert info.value.code == 2
        assert out == ""
        assert "usage:" in err
        assert token in err


@pytest.mark.unit
class TestRepositoryPyproject:
    """Structure only: the repository's own list changes when a later spec adds a version."""

    def test_real_pyproject_validates_and_its_floor_equals_the_lowest_version(self) -> None:
        text = REAL_PYPROJECT.read_text(encoding="utf-8")
        versions = pv.parse_python_versions(text, source=str(REAL_PYPROJECT))
        minors = [int(version.removeprefix("3.")) for version in versions]
        assert versions
        assert minors == list(range(minors[0], minors[0] + len(minors)))
        assert tomllib.loads(text)["project"]["requires-python"] == f">={versions[0]}"

    @pytest.mark.parametrize("fmt", FORMATS)
    def test_cli_output_for_the_real_pyproject_is_the_parsed_list(
        self, capsys: pytest.CaptureFixture[str], fmt: str
    ) -> None:
        versions = pv.parse_python_versions(REAL_PYPROJECT.read_text(encoding="utf-8"), source=str(REAL_PYPROJECT))
        rc = pv.main(["--format", fmt, "--pyproject", str(REAL_PYPROJECT)])
        out, err = capsys.readouterr()
        expected = _compact(versions) if fmt == "json" else versions[0]
        assert rc == 0
        assert out == expected + "\n"
        assert err == ""


def _run_tool(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run `python tools/python_versions.py ...` with the interpreter running the tests."""
    return subprocess.run(
        [sys.executable, str(TOOL_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
    )


@pytest.mark.unit
class TestScriptEntryPoint:
    """The `if __name__ == "__main__"` block, which import-driven tests never reach."""

    def test_json_run_prints_the_list_and_exits_0(self, tmp_path: Path) -> None:
        minors = (11, 12, 13)
        path = _write(tmp_path, _pyproject(minors, _floor(minors)))
        result = _run_tool(["--format", "json", "--pyproject", str(path)], cwd=tmp_path)
        assert result.returncode == 0
        assert result.stdout == _compact(_versions(minors)) + "\n"
        assert result.stderr == ""

    def test_lowest_run_reads_pyproject_toml_from_the_working_directory(self, tmp_path: Path) -> None:
        minors = (10, 11, 9)
        _write(tmp_path, _pyproject(minors, _floor(minors)))
        result = _run_tool(["--format", "lowest"], cwd=tmp_path)
        assert result.returncode == 0
        assert result.stdout == _versions(minors)[0] + "\n"
        assert result.stderr == ""

    def test_validation_failure_exits_1_with_the_message_on_stderr(self, tmp_path: Path) -> None:
        path = _write(tmp_path, _pyproject((12, 14), ">=3.12"))
        result = _run_tool(["--format", "json", "--pyproject", str(path)], cwd=tmp_path)
        assert result.returncode == 1
        assert result.stdout == ""
        assert result.stderr == _msg_not_contiguous(["3.12", "3.14"]) + "\n"

    def test_non_utf8_file_exits_1_with_one_line_and_no_traceback(self, tmp_path: Path) -> None:
        path = tmp_path / "pyproject.toml"
        path.write_bytes(NON_UTF8_BYTES)
        result = _run_tool(["--format", "json", "--pyproject", str(path)], cwd=tmp_path)
        assert result.returncode == 1
        assert result.stdout == ""
        assert result.stderr == f"error: cannot read {path}: {_decode_reason(path)}\n"

    @pytest.mark.parametrize("text", BEYOND_PARSER_LIMITS.values(), ids=list(BEYOND_PARSER_LIMITS))
    def test_toml_beyond_the_parser_limits_exits_1_with_one_line_and_no_traceback(
        self, tmp_path: Path, text: str
    ) -> None:
        path = _write(tmp_path, text)
        result = _run_tool(["--format", "json", "--pyproject", str(path)], cwd=tmp_path)
        prefix = f"error: cannot parse {path}: "
        assert result.returncode == 1
        assert result.stdout == ""
        assert result.stderr.startswith(prefix)
        assert result.stderr[len(prefix) :].strip() != ""
        assert len(result.stderr.splitlines()) == 1
        assert "Traceback" not in result.stderr

    def test_a_minor_of_thousands_of_digits_exits_1_with_one_line_and_no_traceback(self, tmp_path: Path) -> None:
        text = _project_text(
            'requires-python = ">=3.12"',
            f'classifiers = ["{VERSION_PREFIX}3.{IGNORED_MINORS["thousands-of-digits"]}"]',
        )
        path = _write(tmp_path, text)
        result = _run_tool(["--format", "json", "--pyproject", str(path)], cwd=tmp_path)
        assert result.returncode == 1
        assert result.stdout == ""
        assert result.stderr == _render(_msg_no_classifiers(), str(path)) + "\n"
        assert "Traceback" not in result.stderr

    def test_usage_error_exits_2_with_a_usage_message(self, tmp_path: Path) -> None:
        # A missing script also exits 2, so the usage text proves argparse ran.
        result = _run_tool(["--format", "yaml"], cwd=tmp_path)
        assert result.returncode == 2
        assert result.stdout == ""
        assert "usage:" in result.stderr
        assert "yaml" in result.stderr


@pytest.mark.unit
class TestStandardLibraryOnly:
    """Static guard: the module imports only the standard library.

    Section 4.5 "Dependencies": Python standard library only. The planned merge
    gate is meant to import the tool, so a third-party import would break it.
    """

    def test_the_tool_imports_only_the_standard_library_and_uses_tomllib(self) -> None:
        tree = ast.parse(TOOL_PATH.read_text(encoding="utf-8"), filename=str(TOOL_PATH))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0, "relative imports are not the standard library"
                assert node.module is not None
                imported.add(node.module.split(".")[0])

        assert "tomllib" in imported
        assert imported <= set(sys.stdlib_module_names), sorted(imported - set(sys.stdlib_module_names))
