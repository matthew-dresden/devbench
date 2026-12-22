"""Unit tests for `tools.read_constant`.

Covers spec 1 section 4.5 (AC-63): an annotated `NAME: str = "x"` and a plain
`NAME = "x"` print the value and a newline and return 0; the four error messages
(`cannot read`, `cannot parse`, `not found`, `is not a string literal`) return 1
with the exact stderr text and an empty stdout; usage errors exit 2 through
argparse; a target whose top level would write a marker file or raise proves the
module is parsed with `ast` and never imported; sources that overflow the parser
(very long attribute, `not` and `elif` chains) or hold a NUL byte still give the
`cannot parse` line, never a traceback; the default `--path`
(`src/devbench/constants.py`, relative to the working directory) prints the pinned
`GITLEAKS_VERSION` and `GITLEAKS_COMMIT` read from the real constants file (the
constants half of AC-59; its Makefile half is a contract test in
`tests/unit/test_release_workflows.py`); and one real
`python tools/read_constant.py` subprocess per exit code proves the `__main__`
entry point.
"""

from __future__ import annotations

import ast
import dataclasses
import errno
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
import read_constant as rc

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOL_PATH = REPO_ROOT / "tools" / "read_constant.py"

# The section 4.5 default for --path. Messages echo it verbatim (spec 4.8 shows
# `error: GITLEAKS_VERSION not found in src/devbench/constants.py`).
DEFAULT_PATH = "src/devbench/constants.py"

# The two gitleaks pins in src/devbench/constants.py (section 4.5, D47).
GITLEAKS_VERSION_PIN = "8.30.1"
GITLEAKS_COMMIT_PIN = "83d9cd684c87d95d656c1458ef04895a7f1cbd8e"

# The constant every tmp_path fixture below defines or omits.
CONSTANT_NAME = "EXAMPLE_PIN"

SUBPROCESS_TIMEOUT_SECONDS = 60

# Chain lengths that make ast.parse raise something other than SyntaxError. Measured on
# CPython 3.12, 3.14 and 3.15. The `not` and `elif` chains hit the parser's fixed stack of
# about 6000 levels (MemoryError "Parser stack overflowed"; 5000 levels parse, 6000 do not),
# so 8000 fails on every platform. The attribute chain hits the interpreter's recursion or
# C-stack limit (RecursionError): from about 10000 links on 3.12 and from about 100000 on
# 3.14 (90000 still parses there), so 200000 leaves a margin for hosts with another stack size.
NOT_CHAIN_LENGTH = 8000
ELIF_CHAIN_LENGTH = 8000
ATTRIBUTE_CHAIN_LENGTH = 200000


@dataclasses.dataclass(frozen=True)
class Outcome:
    """Exit code and both captured streams of one run, so one assert checks all three."""

    code: int
    out: str
    err: str


def _write_source(directory: Path, text: str, name: str = "constants.py") -> Path:
    """Write ``text`` as UTF-8 bytes (no newline translation) and return its path."""
    path = directory / name
    path.write_bytes(text.encode("utf-8"))
    return path


def _run_main(capsys: pytest.CaptureFixture[str], *argv: str) -> Outcome:
    """Call the importable ``main(argv)`` and capture what it returned and printed."""
    code = rc.main(list(argv))
    captured = capsys.readouterr()
    return Outcome(code=code, out=captured.out, err=captured.err)


def _run_script(*argv: str, cwd: Path) -> Outcome:
    """Run ``python tools/read_constant.py ...`` for real, from ``cwd``."""
    completed = subprocess.run(
        [sys.executable, str(TOOL_PATH), *argv],
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
    )
    return Outcome(code=completed.returncode, out=completed.stdout, err=completed.stderr)


def _assert_one_line_error(outcome: Outcome, prefix: str) -> None:
    """Exit 1, empty stdout, and stderr is exactly ``prefix``, a non-empty reason and a newline."""
    assert outcome.code == 1
    assert outcome.out == ""
    assert re.fullmatch(re.escape(prefix) + r"[^\n]+\n", outcome.err), outcome.err


def _cannot_read_message(path: object, reason: str) -> str:
    """The stderr text for a file that cannot be read: ``reason`` comes from the OS or the UTF-8 decoder."""
    return f"error: cannot read {path}: {reason}\n"


def _utf8_reason(data: bytes) -> str:
    """Why Python's own UTF-8 decoder rejects ``data``, found without going through the tool."""
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        return exc.reason
    pytest.fail("the bytes are valid UTF-8, so no decoder reason exists")


def _side_effect_prelude(marker: Path) -> str:
    """Top-level statements that would write ``marker``, import a missing module and raise if executed."""
    marker_literal = repr(str(marker))
    return "".join(
        [
            "from pathlib import Path\n",
            f"Path({marker_literal}).write_text('executed', encoding='utf-8')\n",
            "import module_that_does_not_exist_anywhere\n",
            "raise RuntimeError('the target module was executed')\n",
        ]
    )


def _attribute_chain_source() -> str:
    """One assignment whose value is a very long attribute chain: ast.parse raises RecursionError."""
    return f"{CONSTANT_NAME} = a" + ".b" * ATTRIBUTE_CHAIN_LENGTH + "\n"


def _not_chain_source() -> str:
    """One assignment whose value is a very long ``not not ...`` chain: ast.parse raises MemoryError."""
    return f"{CONSTANT_NAME} = " + "not " * NOT_CHAIN_LENGTH + "1\n"


def _elif_chain_source() -> str:
    """A very long ``elif`` chain: ast.parse raises MemoryError."""
    return "if x:\n    pass\n" + "elif x:\n    pass\n" * ELIF_CHAIN_LENGTH


def _nul_byte_source() -> str:
    """A well-formed assignment followed by a NUL: ast.parse raises SyntaxError on 3.12 to 3.15."""
    return f'{CONSTANT_NAME} = "x"\x00\n'


# Each case is (file text, stdout expected). The literal is read, never evaluated.
_PRINTS_VALUE_CASES = [
    pytest.param(f'{CONSTANT_NAME}: str = "x"\n', "x\n", id="annotated"),
    pytest.param(f'{CONSTANT_NAME} = "x"\n', "x\n", id="plain"),
    pytest.param(f"{CONSTANT_NAME} = 'x'\n", "x\n", id="single-quoted"),
    pytest.param(f'{CONSTANT_NAME}: str = ""\n', "\n", id="empty-string"),
    pytest.param(f'{CONSTANT_NAME} = "  padded  "\n', "  padded  \n", id="whitespace-is-kept"),
    pytest.param(f'{CONSTANT_NAME} = "a\\nb"\n', "a\nb\n", id="escaped-newline-in-value"),
    pytest.param(f'{CONSTANT_NAME} = "caf\u00e9"\n', "caf\u00e9\n", id="non-ascii-value"),
    pytest.param(f'{CONSTANT_NAME} = "a" "b"\n', "ab\n", id="adjacent-literals-are-one-literal"),
    pytest.param(f'{CONSTANT_NAME}: str = "x"  # trailing comment\n', "x\n", id="trailing-comment"),
    pytest.param(f'{CONSTANT_NAME} = "x"\r\n', "x\n", id="crlf-line-endings"),
    pytest.param(f'{CONSTANT_NAME} = "x"', "x\n", id="no-trailing-newline-in-file"),
]


@pytest.mark.unit
class TestPrintsStringConstant:
    @pytest.mark.parametrize(("source", "expected_stdout"), _PRINTS_VALUE_CASES)
    def test_prints_the_value_and_a_newline_and_returns_zero(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        source: str,
        expected_stdout: str,
    ) -> None:
        target = _write_source(tmp_path, source)

        outcome = _run_main(capsys, CONSTANT_NAME, "--path", str(target))

        assert outcome == Outcome(code=0, out=expected_stdout, err="")

    def test_reads_only_the_named_constant_from_a_realistic_module(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = (
            '"""Module docstring."""\n'
            "\n"
            "from __future__ import annotations\n"
            "\n"
            "import os\n"
            "\n"
            "OTHER_INT: int = 3\n"
            'OTHER_STR = "other"\n'
            "COMPUTED = OTHER_INT * 2\n"
            f'{CONSTANT_NAME}: str = "wanted"\n'
            "FROM_ENVIRONMENT = os.sep\n"
        )
        target = _write_source(tmp_path, source)

        outcome = _run_main(capsys, CONSTANT_NAME, "--path", str(target))

        assert outcome == Outcome(code=0, out="wanted\n", err="")


# Valid modules in which CONSTANT_NAME is never assigned at the top level. Each is a
# near miss for a careless matcher: a longer or shorter name, another case, an
# attribute, a subscript or a tuple target, an annotation with no value (it binds
# nothing), an import, a def, a class, and a constant that lives only inside a
# function or class body (top level only).
_NOT_ASSIGNED_SOURCES: dict[str, str] = {
    "empty-file": "",
    "longer-name": f'{CONSTANT_NAME}_SUFFIX = "suffix"\n',
    "prefixed-name": f'PREFIX_{CONSTANT_NAME} = "prefix"\n',
    "other-case": f'{CONSTANT_NAME.lower()} = "lower"\n',
    "attribute-target": f'holder.{CONSTANT_NAME} = "attribute"\n',
    "annotated-attribute-target": 'holder.attr: str = "annotated attribute"\n',
    "subscript-target": f'registry["{CONSTANT_NAME}"] = "subscript"\n',
    "tuple-target-of-other-names": 'first, second = "a", "b"\n',
    "annotation-only-declaration": f"{CONSTANT_NAME}: str\n",
    "import-binding": f"from elsewhere import {CONSTANT_NAME}\n",
    "function-definition": f"def {CONSTANT_NAME}() -> None: ...\n",
    "class-definition": f"class {CONSTANT_NAME}: ...\n",
    "inside-function-body": f'def build() -> str:\n    {CONSTANT_NAME} = "local"\n    return {CONSTANT_NAME}\n',
    "inside-class-body": f'class Holder:\n    {CONSTANT_NAME}: str = "member"\n',
}


@pytest.mark.unit
class TestNotFound:
    @pytest.mark.parametrize("source", list(_NOT_ASSIGNED_SOURCES.values()), ids=list(_NOT_ASSIGNED_SOURCES))
    def test_a_name_never_assigned_at_the_top_level_is_not_found(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], source: str
    ) -> None:
        target = _write_source(tmp_path, source)

        outcome = _run_main(capsys, CONSTANT_NAME, "--path", str(target))

        assert outcome == Outcome(code=1, out="", err=f"error: {CONSTANT_NAME} not found in {target}\n")

    def test_near_misses_do_not_hide_the_real_constant(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = "".join(_NOT_ASSIGNED_SOURCES.values()) + f'{CONSTANT_NAME}: str = "wanted"\n'
        target = _write_source(tmp_path, source)

        outcome = _run_main(capsys, CONSTANT_NAME, "--path", str(target))

        assert outcome == Outcome(code=0, out="wanted\n", err="")

    def test_relative_path_is_echoed_as_given_not_resolved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write_source(tmp_path, "UNRELATED = 1\n", name="relative.py")
        monkeypatch.chdir(tmp_path)

        outcome = _run_main(capsys, CONSTANT_NAME, "--path", "relative.py")

        assert outcome == Outcome(code=1, out="", err=f"error: {CONSTANT_NAME} not found in relative.py\n")


# Assignments of CONSTANT_NAME whose value is not a str literal: another constant
# type, a container, an expression, a name, a call, a subscript or an f-string.
_NOT_A_STRING_LITERAL_SOURCES: dict[str, str] = {
    "integer": f"{CONSTANT_NAME} = 1\n",
    "annotated-integer": f"{CONSTANT_NAME}: int = 1\n",
    "none": f"{CONSTANT_NAME} = None\n",
    "boolean": f"{CONSTANT_NAME} = True\n",
    "bytes": f"{CONSTANT_NAME} = b'x'\n",
    "tuple-of-strings": f'{CONSTANT_NAME} = ("a", "b")\n',
    "list-of-strings": f'{CONSTANT_NAME} = ["a"]\n',
    "concatenation": f'{CONSTANT_NAME} = "a" + "b"\n',
    "name-reference": f"{CONSTANT_NAME} = ANOTHER\n",
    "call": f"{CONSTANT_NAME}: str = str(1)\n",
    "subscript": f'{CONSTANT_NAME} = ENVIRONMENT["X"]\n',
    "f-string": f'{CONSTANT_NAME} = f"v{{1}}"\n',
}


@pytest.mark.unit
class TestNotAStringLiteral:
    @pytest.mark.parametrize(
        "source", list(_NOT_A_STRING_LITERAL_SOURCES.values()), ids=list(_NOT_A_STRING_LITERAL_SOURCES)
    )
    def test_a_non_literal_value_is_reported_and_nothing_is_printed(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], source: str
    ) -> None:
        target = _write_source(tmp_path, source)

        outcome = _run_main(capsys, CONSTANT_NAME, "--path", str(target))

        assert outcome == Outcome(code=1, out="", err=f"error: {CONSTANT_NAME} in {target} is not a string literal\n")


# Modules that assign CONSTANT_NAME more than once at the top level, with the value the
# last assignment gives it. An annotation with no value binds nothing, and an assignment
# to any other name leaves the constant alone.
_LAST_ASSIGNMENT_VALUE_CASES = [
    pytest.param(f'{CONSTANT_NAME} = "a"\n{CONSTANT_NAME} = "b"\n', "b", id="plain-then-plain"),
    pytest.param(
        f'{CONSTANT_NAME} = "a"\n{CONSTANT_NAME} = "b"\n{CONSTANT_NAME} = "c"\n', "c", id="three-plain-assignments"
    ),
    pytest.param(f'{CONSTANT_NAME} = "a"\n{CONSTANT_NAME}: str = "b"\n', "b", id="plain-then-annotated"),
    pytest.param(f'{CONSTANT_NAME}: str = "a"\n{CONSTANT_NAME} = "b"\n', "b", id="annotated-then-plain"),
    pytest.param(f'{CONSTANT_NAME}: str = "a"\n{CONSTANT_NAME}: str = "b"\n', "b", id="annotated-twice"),
    pytest.param(f'{CONSTANT_NAME} = compute()\n{CONSTANT_NAME} = "b"\n', "b", id="literal-after-non-literal"),
    pytest.param(f'{CONSTANT_NAME} = "a"\n{CONSTANT_NAME}: str\n', "a", id="annotation-only-after-an-assignment"),
    pytest.param(
        f'{CONSTANT_NAME} = "a"\n{CONSTANT_NAME} = "b"\n{CONSTANT_NAME}: str\n',
        "b",
        id="annotation-only-after-two-assignments",
    ),
    pytest.param(f'{CONSTANT_NAME}: str\n{CONSTANT_NAME} = "a"\n', "a", id="annotation-only-before-an-assignment"),
    pytest.param(
        f'{CONSTANT_NAME} = "a"\n{CONSTANT_NAME}_SUFFIX = "z"\nother = 1\n', "a", id="later-assignments-of-other-names"
    ),
]

# Modules whose last assignment of CONSTANT_NAME is not a string literal, even though an
# earlier one is.
_LAST_ASSIGNMENT_NON_LITERAL_SOURCES: dict[str, str] = {
    "call-after-plain": f'{CONSTANT_NAME} = "a"\n{CONSTANT_NAME} = compute()\n',
    "integer-after-annotated": f'{CONSTANT_NAME}: str = "a"\n{CONSTANT_NAME}: int = 1\n',
    "non-literal-after-two-literals": f'{CONSTANT_NAME} = "a"\n{CONSTANT_NAME} = "b"\n{CONSTANT_NAME} = compute()\n',
}


@pytest.mark.unit
class TestLastAssignmentWins:
    """A name assigned more than once at the top level has the value of its last assignment, as on import."""

    @pytest.mark.parametrize(("source", "expected"), _LAST_ASSIGNMENT_VALUE_CASES)
    def test_read_constant_returns_the_last_value(self, tmp_path: Path, source: str, expected: str) -> None:
        target = _write_source(tmp_path, source)

        assert rc.read_constant(CONSTANT_NAME, str(target)) == expected

    @pytest.mark.parametrize(("source", "expected"), _LAST_ASSIGNMENT_VALUE_CASES)
    def test_main_prints_the_last_value(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], source: str, expected: str
    ) -> None:
        target = _write_source(tmp_path, source)

        outcome = _run_main(capsys, CONSTANT_NAME, "--path", str(target))

        assert outcome == Outcome(code=0, out=f"{expected}\n", err="")

    @pytest.mark.parametrize(
        "source", list(_LAST_ASSIGNMENT_NON_LITERAL_SOURCES.values()), ids=list(_LAST_ASSIGNMENT_NON_LITERAL_SOURCES)
    )
    def test_read_constant_raises_when_the_last_value_is_not_a_string_literal(
        self, tmp_path: Path, source: str
    ) -> None:
        target = _write_source(tmp_path, source)

        with pytest.raises(rc.ConstantError) as excinfo:
            rc.read_constant(CONSTANT_NAME, str(target))

        assert str(excinfo.value) == f"{CONSTANT_NAME} in {target} is not a string literal"

    @pytest.mark.parametrize(
        "source", list(_LAST_ASSIGNMENT_NON_LITERAL_SOURCES.values()), ids=list(_LAST_ASSIGNMENT_NON_LITERAL_SOURCES)
    )
    def test_main_reports_when_the_last_value_is_not_a_string_literal(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], source: str
    ) -> None:
        target = _write_source(tmp_path, source)

        outcome = _run_main(capsys, CONSTANT_NAME, "--path", str(target))

        assert outcome == Outcome(code=1, out="", err=f"error: {CONSTANT_NAME} in {target} is not a string literal\n")


_UNPARSABLE_SOURCES: dict[str, str] = {
    "unterminated-bracket": f"{CONSTANT_NAME} = (\n",
    "unterminated-string": f'{CONSTANT_NAME} = "unterminated\n',
    "not-python": "def broken(:\n",
    "unexpected-indent": "  indented = 1\n",
    # The whole file is parsed, so a good constant above a bad line is still an error.
    "valid-constant-then-garbage": f'{CONSTANT_NAME} = "x"\nthis is not python (\n',
}


@pytest.mark.unit
class TestFileErrors:
    def test_a_missing_file_cannot_be_read(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        target = tmp_path / "absent.py"

        outcome = _run_main(capsys, CONSTANT_NAME, "--path", str(target))

        expected = _cannot_read_message(target, os.strerror(errno.ENOENT))
        assert outcome == Outcome(code=1, out="", err=expected)

    def test_a_directory_cannot_be_read(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        outcome = _run_main(capsys, CONSTANT_NAME, "--path", str(tmp_path))

        expected = _cannot_read_message(tmp_path, os.strerror(errno.EISDIR))
        assert outcome == Outcome(code=1, out="", err=expected)

    @pytest.mark.parametrize("source", list(_UNPARSABLE_SOURCES.values()), ids=list(_UNPARSABLE_SOURCES))
    def test_invalid_python_cannot_be_parsed(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], source: str
    ) -> None:
        target = _write_source(tmp_path, source)

        outcome = _run_main(capsys, CONSTANT_NAME, "--path", str(target))

        _assert_one_line_error(outcome, f"error: cannot parse {target}: ")

    @pytest.mark.parametrize(
        "tail",
        [
            pytest.param(b' = "\xff"\n', id="invalid-start-byte"),
            pytest.param(b' = "caf\xe9"\n', id="invalid-continuation-byte"),
            pytest.param(b' = "caf\xc3', id="sequence-cut-off-at-the-end-of-the-file"),
        ],
    )
    def test_undecodable_bytes_cannot_be_read_as_utf_8(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], tail: bytes
    ) -> None:
        data = CONSTANT_NAME.encode("ascii") + tail
        target = tmp_path / "undecodable.py"
        target.write_bytes(data)

        outcome = _run_main(capsys, CONSTANT_NAME, "--path", str(target))

        expected = _cannot_read_message(target, f"not valid UTF-8 ({_utf8_reason(data)})")
        assert outcome == Outcome(code=1, out="", err=expected)


_PARSER_FAILURE_SOURCES: dict[str, Callable[[], str]] = {
    "attribute-chain-recursion-error": _attribute_chain_source,
    "not-chain-parser-stack-overflow": _not_chain_source,
    "elif-chain-parser-stack-overflow": _elif_chain_source,
    # A NUL byte is a SyntaxError on every interpreter this project supports.
    "nul-byte": _nul_byte_source,
}


@pytest.mark.unit
class TestParserLimits:
    """A source ast.parse cannot take is still an ``error: cannot parse`` line, never a traceback."""

    @pytest.mark.parametrize("build", list(_PARSER_FAILURE_SOURCES.values()), ids=list(_PARSER_FAILURE_SOURCES))
    def test_a_source_the_parser_cannot_handle_is_a_cannot_parse_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], build: Callable[[], str]
    ) -> None:
        marker = tmp_path / "executed.marker"
        module_name = "read_constant_parser_limit_probe"
        target = _write_source(tmp_path, _side_effect_prelude(marker) + build(), name=f"{module_name}.py")

        outcome = _run_main(capsys, CONSTANT_NAME, "--path", str(target))

        _assert_one_line_error(outcome, f"error: cannot parse {target}: ")
        assert "Traceback" not in outcome.err
        assert not marker.exists()
        assert module_name not in sys.modules


@pytest.mark.unit
class TestUsageErrors:
    @pytest.mark.parametrize(
        "argv",
        [
            pytest.param([], id="no-arguments"),
            pytest.param(["--unknown"], id="unknown-option"),
            pytest.param([CONSTANT_NAME, "--path"], id="path-without-value"),
            pytest.param([CONSTANT_NAME, "SECOND_NAME"], id="two-names"),
        ],
    )
    def test_usage_errors_exit_two_with_a_usage_message_on_stderr(
        self, capsys: pytest.CaptureFixture[str], argv: list[str]
    ) -> None:
        with pytest.raises(SystemExit) as excinfo:
            rc.main(argv)

        captured = capsys.readouterr()
        assert excinfo.value.code == 2
        assert captured.out == ""
        assert "usage:" in captured.err


@pytest.mark.unit
class TestNeverImportsTheTarget:
    @pytest.mark.parametrize(
        ("constant_line", "expected_code", "expected_stdout"),
        [
            pytest.param(f'{CONSTANT_NAME}: str = "x"\n', 0, "x\n", id="found"),
            pytest.param("", 1, "", id="not-found"),
            pytest.param(f"{CONSTANT_NAME} = compute()\n", 1, "", id="not-a-string-literal"),
        ],
    )
    def test_the_target_is_parsed_but_never_imported_or_executed(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        constant_line: str,
        expected_code: int,
        expected_stdout: str,
    ) -> None:
        marker = tmp_path / "executed.marker"
        module_name = "read_constant_target_probe"
        target = _write_source(tmp_path, _side_effect_prelude(marker) + constant_line, name=f"{module_name}.py")

        outcome = _run_main(capsys, CONSTANT_NAME, "--path", str(target))

        assert outcome.code == expected_code
        assert outcome.out == expected_stdout
        assert not marker.exists()
        assert module_name not in sys.modules


@pytest.mark.unit
class TestDefaultPath:
    @pytest.mark.parametrize(
        ("name", "expected_value"),
        [
            pytest.param("GITLEAKS_VERSION", GITLEAKS_VERSION_PIN, id="GITLEAKS_VERSION"),
            pytest.param("GITLEAKS_COMMIT", GITLEAKS_COMMIT_PIN, id="GITLEAKS_COMMIT"),
        ],
    )
    def test_the_real_constants_file_holds_the_pins(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        name: str,
        expected_value: str,
    ) -> None:
        monkeypatch.chdir(REPO_ROOT)

        outcome = _run_main(capsys, name)

        assert outcome == Outcome(code=0, out=f"{expected_value}\n", err="")

    def test_the_default_is_src_devbench_constants_py_relative_to_the_working_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        default_file = tmp_path / DEFAULT_PATH
        default_file.parent.mkdir(parents=True)
        _write_source(default_file.parent, f'{CONSTANT_NAME} = "from-the-default"\n', name=default_file.name)
        monkeypatch.chdir(tmp_path)

        outcome = _run_main(capsys, CONSTANT_NAME)

        assert outcome == Outcome(code=0, out="from-the-default\n", err="")

    def test_an_explicit_path_overrides_the_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        default_file = tmp_path / DEFAULT_PATH
        default_file.parent.mkdir(parents=True)
        _write_source(default_file.parent, f'{CONSTANT_NAME} = "from-the-default"\n', name=default_file.name)
        explicit = _write_source(tmp_path, f'{CONSTANT_NAME} = "from-the-option"\n', name="explicit.py")
        monkeypatch.chdir(tmp_path)

        outcome = _run_main(capsys, CONSTANT_NAME, "--path", str(explicit))

        assert outcome == Outcome(code=0, out="from-the-option\n", err="")

    def test_a_missing_default_file_is_echoed_verbatim(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.chdir(tmp_path)

        outcome = _run_main(capsys, "GITLEAKS_VERSION")

        expected = _cannot_read_message(DEFAULT_PATH, os.strerror(errno.ENOENT))
        assert outcome == Outcome(code=1, out="", err=expected)

    def test_a_default_file_without_the_constant_gives_the_spec_4_8_message(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        default_file = tmp_path / DEFAULT_PATH
        default_file.parent.mkdir(parents=True)
        _write_source(default_file.parent, "UNRELATED = 1\n", name=default_file.name)
        monkeypatch.chdir(tmp_path)

        outcome = _run_main(capsys, "GITLEAKS_VERSION")

        assert outcome == Outcome(code=1, out="", err=f"error: GITLEAKS_VERSION not found in {DEFAULT_PATH}\n")


@pytest.mark.unit
class TestScriptEntryPoint:
    """Real `python tools/read_constant.py` runs: the `__main__` block returns main()'s exit code."""

    def test_prints_the_value_and_exits_zero(self, tmp_path: Path) -> None:
        target = _write_source(tmp_path, f'{CONSTANT_NAME}: str = "x"\n')

        outcome = _run_script(CONSTANT_NAME, "--path", str(target), cwd=tmp_path)

        assert outcome == Outcome(code=0, out="x\n", err="")

    def test_the_default_path_prints_the_gitleaks_version_as_the_makefile_reads_it(self) -> None:
        outcome = _run_script("GITLEAKS_VERSION", cwd=REPO_ROOT)

        assert outcome == Outcome(code=0, out=f"{GITLEAKS_VERSION_PIN}\n", err="")

    def test_a_lookup_error_exits_one_with_the_message_on_stderr(self, tmp_path: Path) -> None:
        target = _write_source(tmp_path, "UNRELATED = 1\n")

        outcome = _run_script(CONSTANT_NAME, "--path", str(target), cwd=tmp_path)

        assert outcome == Outcome(code=1, out="", err=f"error: {CONSTANT_NAME} not found in {target}\n")

    @pytest.mark.parametrize(("source", "expected"), _LAST_ASSIGNMENT_VALUE_CASES)
    def test_the_last_assignment_wins(self, tmp_path: Path, source: str, expected: str) -> None:
        target = _write_source(tmp_path, source)

        outcome = _run_script(CONSTANT_NAME, "--path", str(target), cwd=tmp_path)

        assert outcome == Outcome(code=0, out=f"{expected}\n", err="")

    @pytest.mark.parametrize(
        "source", list(_LAST_ASSIGNMENT_NON_LITERAL_SOURCES.values()), ids=list(_LAST_ASSIGNMENT_NON_LITERAL_SOURCES)
    )
    def test_a_non_literal_last_assignment_exits_one(self, tmp_path: Path, source: str) -> None:
        target = _write_source(tmp_path, source)

        outcome = _run_script(CONSTANT_NAME, "--path", str(target), cwd=tmp_path)

        assert outcome == Outcome(code=1, out="", err=f"error: {CONSTANT_NAME} in {target} is not a string literal\n")

    def test_a_missing_file_exits_one_with_the_operating_system_reason(self, tmp_path: Path) -> None:
        target = tmp_path / "absent.py"

        outcome = _run_script(CONSTANT_NAME, "--path", str(target), cwd=tmp_path)

        expected = _cannot_read_message(target, os.strerror(errno.ENOENT))
        assert outcome == Outcome(code=1, out="", err=expected)

    def test_a_source_that_overflows_the_parser_exits_one_with_a_cannot_parse_line(self, tmp_path: Path) -> None:
        target = _write_source(tmp_path, _not_chain_source())

        outcome = _run_script(CONSTANT_NAME, "--path", str(target), cwd=tmp_path)

        _assert_one_line_error(outcome, f"error: cannot parse {target}: ")
        assert "Traceback" not in outcome.err

    def test_a_usage_error_exits_two(self, tmp_path: Path) -> None:
        outcome = _run_script(cwd=tmp_path)

        assert outcome.code == 2
        assert outcome.out == ""
        assert "usage:" in outcome.err


@pytest.mark.unit
class TestStandardLibraryOnly:
    def test_the_tool_imports_only_the_standard_library_and_uses_ast(self) -> None:
        # Section 4.5 "Dependencies": Python standard library only.
        tree = ast.parse(TOOL_PATH.read_text(encoding="utf-8"), filename=str(TOOL_PATH))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0, "relative imports are not the standard library"
                assert node.module is not None
                imported.add(node.module.split(".")[0])

        assert "ast" in imported
        assert imported <= set(sys.stdlib_module_names), sorted(imported - set(sys.stdlib_module_names))
