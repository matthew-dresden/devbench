"""No test chooses its own git identity or works around a commit hook.

The operator's commit guard refuses a commit whose author or committer is not
the identity its policy expects for the folder, so a test repository must commit
as whatever identity git resolves. ``tests/git_identity.py`` writes a fallback
only when git resolves none; every other file under ``tests/`` calls it instead
of setting an identity. This test scans every ``*.py`` file under ``tests/`` and
fails with one line per offending line.

It flags, per line, a config call that names one of the two identity keys, a
``-c`` flag that sets one, the author and committer environment variables, the
author argument to git, and the ways around a hook (the flag that skips hooks,
the hooks path setting and the config-injection environment variables). The
hook kind has no allowlist entry: no file may contain it.

Every forbidden token below is assembled from fragments so that neither this
scan nor a command guard matches this file's own source, and the failing cases
write their files under ``tmp_path`` at test time, so no tracked file holds a
forbidden token.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
TESTS_DIRECTORY = "tests"

# ---------------------------------------------------------------------------
# Forbidden tokens, assembled from fragments.
# ---------------------------------------------------------------------------
_DOT = "."
USER_NAME = "user" + _DOT + "name"
USER_EMAIL = "user" + _DOT + "email"
IDENTITY_ENV_KEYS = tuple("GIT_" + who + "_" + what for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL"))
OTHER_AUTHOR_ENV_KEY = "GIT_" + "AUTHOR_" + "DATE"
AUTHOR_ARGUMENT = "--" + "author"
SKIP_HOOKS_FLAG = "--no" + "-verify"
HOOKS_PATH_SETTING = "core" + _DOT + "hooksPath"
_CONFIG_ENV_PREFIX = "GIT" + "_CONFIG_"
CONFIG_ENV_KEYS = tuple(
    _CONFIG_ENV_PREFIX + suffix for suffix in ("GLOBAL", "NOSYSTEM", "COUNT", "KEY_0", "KEY_7", "VALUE_0", "VALUE_12")
)

# ---------------------------------------------------------------------------
# What the scan looks for. A rule is a kind label and the pattern that finds it in one line.
# ---------------------------------------------------------------------------
KIND_CONFIG_CALL = "config call"
KIND_CONFIG_FLAG = "config flag"
KIND_ENVIRONMENT = "environment variable"
KIND_AUTHOR_ARGUMENT = "author argument"
KIND_HOOK_BYPASS = "hook bypass"

_IDENTITY_KEY = r"user\.(?:name|email)\b"

# Rules whose hits an allowlist entry can excuse.
IDENTITY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (KIND_CONFIG_CALL, re.compile(r"^(?=.*\bconfig\b).*\b" + _IDENTITY_KEY)),
    (KIND_CONFIG_FLAG, re.compile(r"(?<![\w-])-c(?:[\"']?\s*,)?\s*[\"']?" + _IDENTITY_KEY)),
    (KIND_ENVIRONMENT, re.compile(r"\bGIT_(?:AUTHOR|COMMITTER)_(?:NAME|EMAIL)\b")),
    (KIND_AUTHOR_ARGUMENT, re.compile(r"(?<![\w-])" + re.escape(AUTHOR_ARGUMENT) + r"(?![\w-])")),
)

# Rules no allowlist entry can excuse.
HOOK_BYPASS_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        KIND_HOOK_BYPASS,
        re.compile(
            "|".join(
                (
                    r"(?<![\w-])" + re.escape(SKIP_HOOKS_FLAG) + r"(?![\w-])",
                    re.escape(HOOKS_PATH_SETTING),
                    r"\b" + _CONFIG_ENV_PREFIX + r"(?:GLOBAL|NOSYSTEM|COUNT|KEY_\d+|VALUE_\d+)\b",
                )
            )
        ),
    ),
)

# ---------------------------------------------------------------------------
# The allowlist: exact paths relative to the repository root, each with its reason.
# ---------------------------------------------------------------------------
ALLOWED_FILES: dict[str, str] = {
    # Writes the fallback identity when git resolves none (FR-1).
    "tests/git_identity.py": "writes the fallback identity",
    # Builds its own patterns from fragments so it never matches itself.
    "tests/unit/test_no_hardcoded_git_identity.py": "builds its patterns from fragments",
}
# One stripped line per file. The release workflow's bot-identity commands are asserted as strings and
# run no git with them; the rest of that file is scanned like any other.
BOT_IDENTITY_ASSERTION = (
    'assert run.git_calls == [f"config ' + USER_NAME + ' {bot}", f"config ' + USER_EMAIL + ' {email}"]'
)
ALLOWED_LINES: dict[str, str] = {
    "tests/unit/test_release_workflows.py": BOT_IDENTITY_ASSERTION,
}

FAILURE_TEMPLATE = (
    "{path}:{line} sets a git identity ({kind}). "
    "Let git choose it: call git_identity.ensure_identity(repo) after `git init` and before the first commit."
)


class UnreadableTestFileError(RuntimeError):
    """A file under ``tests/`` could not be read as UTF-8 text, so it cannot be scanned."""


class Violation(NamedTuple):
    path: str
    line: int
    kind: str

    def message(self) -> str:
        return FAILURE_TEMPLATE.format(path=self.path, line=self.line, kind=self.kind)


def _read_lines(path: Path, relative: str) -> list[str]:
    try:
        return path.read_text(encoding="utf-8").split("\n")
    except (OSError, UnicodeDecodeError) as error:
        raise UnreadableTestFileError(f"{relative} cannot be read as UTF-8 text: {error}") from error


def _python_files(root: Path) -> list[Path]:
    return sorted((root / TESTS_DIRECTORY).rglob("*.py"))


def _violations_in(
    relative: str, lines: list[str], allowed_files: Mapping[str, str], allowed_lines: Mapping[str, str]
) -> list[Violation]:
    found: list[Violation] = []
    for number, line in enumerate(lines, start=1):
        for kind, pattern in HOOK_BYPASS_RULES:
            if pattern.search(line):
                found.append(Violation(relative, number, kind))
        if relative in allowed_files or line.strip() == allowed_lines.get(relative):
            continue
        for kind, pattern in IDENTITY_RULES:
            if pattern.search(line):
                found.append(Violation(relative, number, kind))
    return found


def find_violations(
    root: Path,
    *,
    allowed_files: Mapping[str, str] = ALLOWED_FILES,
    allowed_lines: Mapping[str, str] = ALLOWED_LINES,
) -> list[str]:
    """Return one failure message per offending line under ``root/tests``, in path and line order."""
    violations: list[Violation] = []
    for path in _python_files(root):
        relative = path.relative_to(root).as_posix()
        violations.extend(_violations_in(relative, _read_lines(path, relative), allowed_files, allowed_lines))
    return [violation.message() for violation in violations]


def assert_no_git_identity_outside_the_allowlist(root: Path) -> None:
    violations = find_violations(root)
    if violations:
        # Raised directly, not through ``assert``: pytest's assertion rewriting would indent every line of a
        # multi-line message after the first, and the FR-3 message is exactly one unindented line per hit.
        raise AssertionError("\n".join(violations))


def _write(root: Path, relative: str, text: str) -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _expected(path: str, line: int, kind: str) -> str:
    """The FR-3 failure message, spelled out independently of the template under test."""
    return (
        f"{path}:{line} sets a git identity ({kind}). "
        "Let git choose it: call git_identity.ensure_identity(repo) after `git init` and before the first commit."
    )


GENERATED = "tests/unit/test_generated.py"

IDENTITY_CASES = [
    pytest.param(
        f'subprocess.run(["git", "config", "{USER_NAME}", "A"], check=True)', KIND_CONFIG_CALL, id="name-list"
    ),
    pytest.param(
        f'subprocess.run(["git", "config", "{USER_EMAIL}", "a@b"], check=True)', KIND_CONFIG_CALL, id="email-list"
    ),
    pytest.param(f'run_git(repo, "config", "{USER_NAME}", "A")', KIND_CONFIG_CALL, id="name-helper"),
    pytest.param(f'self.git("config", "{USER_EMAIL}", "a@b")', KIND_CONFIG_CALL, id="email-method"),
    pytest.param(f'    _run(["-C", str(repo), "config", "{USER_NAME}", "A"])', KIND_CONFIG_CALL, id="name-indented"),
    pytest.param(f'commands = f"config {USER_NAME} {{bot}}"', KIND_CONFIG_CALL, id="name-in-fstring"),
    pytest.param(f'["git", "-c", "{USER_NAME}=A", "commit"]', KIND_CONFIG_FLAG, id="flag-name-list"),
    pytest.param(f'["git", "-c", "{USER_EMAIL}=a@b", "commit"]', KIND_CONFIG_FLAG, id="flag-email-list"),
    pytest.param(f'cmd = "git -c {USER_NAME}=A commit"', KIND_CONFIG_FLAG, id="flag-name-string"),
    pytest.param(f"cmd = 'git -c {USER_EMAIL}=a@b commit'", KIND_CONFIG_FLAG, id="flag-email-string"),
    *[
        pytest.param(f'env = {{"{key}": "x"}}', KIND_ENVIRONMENT, id=f"env-mapping-{key.lower()}")
        for key in IDENTITY_ENV_KEYS
    ],
    pytest.param(f'os.environ["{IDENTITY_ENV_KEYS[0]}"] = "x"', KIND_ENVIRONMENT, id="env-assignment"),
    pytest.param(f'["git", "commit", "{AUTHOR_ARGUMENT}", "A <a@b>"]', KIND_AUTHOR_ARGUMENT, id="author-list"),
    pytest.param(f'cmd = "git commit {AUTHOR_ARGUMENT}=A"', KIND_AUTHOR_ARGUMENT, id="author-equals"),
]

HOOK_BYPASS_CASES = [
    pytest.param(f'["git", "commit", "{SKIP_HOOKS_FLAG}", "-m", "x"]', id="skip-hooks-flag"),
    pytest.param(f'["git", "-c", "{HOOKS_PATH_SETTING}=/dev/null", "commit"]', id="hooks-path-flag"),
    pytest.param(f'cmd = "git -c {HOOKS_PATH_SETTING}=/dev/null commit"', id="hooks-path-string"),
    *[pytest.param(f'env["{key}"] = "x"', id=f"config-env-{key.lower()}") for key in CONFIG_ENV_KEYS],
]

NEAR_MISS_LINES = [
    pytest.param("ensure_identity(repo, env=_clean_env())", id="the-helper-call"),
    pytest.param(
        'def init_scratch_repo(tmp_path: Path, *, dir_name: str = "repo") -> Path:', id="no-identity-parameters"
    ),
    pytest.param('author_name = "kept as a variable name"', id="author-name-variable"),
    pytest.param(f'subprocess.run(["git", "log", "{AUTHOR_ARGUMENT}-date-order"])', id="author-date-order-flag"),
    pytest.param(f'assert IDENTITY_KEYS == ("{USER_NAME}", "{USER_EMAIL}")', id="key-names-without-a-config-call"),
    pytest.param('repo_config = tmp_path / "config"', id="config-as-part-of-a-name"),
    pytest.param(f'env["{OTHER_AUTHOR_ENV_KEY}"] = "x"', id="other-author-variable"),
    pytest.param(f'env["{_CONFIG_ENV_PREFIX}PARAMETERS"] = "x"', id="config-variable-outside-fr3"),
    pytest.param('subprocess.run(["bash", "-c", "echo hello"])', id="shell-c-flag"),
]


class TestTheFinishedTree:
    def test_no_file_under_tests_sets_a_git_identity_outside_the_allowlist(self) -> None:
        assert_no_git_identity_outside_the_allowlist(REPO_ROOT)

    def test_the_scan_reaches_the_test_files_it_is_meant_to_police(self) -> None:
        scanned = {path.relative_to(REPO_ROOT).as_posix() for path in _python_files(REPO_ROOT)}

        assert len(scanned) > 100, f"expected the whole test tree, scanned {len(scanned)} files"
        assert {
            "tests/conftest.py",
            "tests/test_git_identity.py",
            "tests/unit/test_release_ops.py",
            "tests/unit/test_release_workflows.py",
            "tests/test_integration/test_tdd_red_gate_e2e.py",
        } <= scanned

    @pytest.mark.parametrize("relative", [*ALLOWED_FILES, *ALLOWED_LINES])
    def test_every_allowlisted_path_exists(self, relative: str) -> None:
        assert (REPO_ROOT / relative).is_file(), f"{relative} is allowlisted but is not a file; drop the entry"

    @pytest.mark.parametrize(("relative", "line"), ALLOWED_LINES.items())
    def test_every_allowlisted_line_appears_exactly_once_in_its_file(self, relative: str, line: str) -> None:
        lines = [text.strip() for text in (REPO_ROOT / relative).read_text(encoding="utf-8").split("\n")]

        assert lines.count(line) == 1, f"{relative} must hold the allowlisted line exactly once; update the allowlist"


class TestAGeneratedFileThatSetsAnIdentity:
    @pytest.mark.parametrize(("line", "kind"), IDENTITY_CASES)
    def test_fails_with_the_fr3_message_naming_path_line_and_kind(self, tmp_path: Path, line: str, kind: str) -> None:
        _write(tmp_path, GENERATED, f"import os\n\n{line}\n")

        assert find_violations(tmp_path) == [_expected(GENERATED, 3, kind)]

    @pytest.mark.parametrize(("line", "kind"), IDENTITY_CASES)
    def test_makes_the_scan_assertion_fail_with_that_message(self, tmp_path: Path, line: str, kind: str) -> None:
        _write(tmp_path, GENERATED, f"{line}\n")

        with pytest.raises(AssertionError) as excinfo:
            assert_no_git_identity_outside_the_allowlist(tmp_path)

        assert str(excinfo.value) == _expected(GENERATED, 1, kind)

    def test_every_offending_line_in_every_file_is_reported_in_path_and_line_order(self, tmp_path: Path) -> None:
        _write(tmp_path, "tests/test_b.py", f'ok = 1\nrun_git("config", "{USER_NAME}", "A")\n')
        _write(tmp_path, "tests/a/test_a.py", f'env = {{"{IDENTITY_ENV_KEYS[0]}": "x"}}\nrun("{AUTHOR_ARGUMENT}")\n')

        with pytest.raises(AssertionError) as excinfo:
            assert_no_git_identity_outside_the_allowlist(tmp_path)

        assert str(excinfo.value).split("\n") == [
            _expected("tests/a/test_a.py", 1, KIND_ENVIRONMENT),
            _expected("tests/a/test_a.py", 2, KIND_AUTHOR_ARGUMENT),
            _expected("tests/test_b.py", 2, KIND_CONFIG_CALL),
        ]

    def test_a_line_that_matches_two_rules_is_reported_once_per_rule(self, tmp_path: Path) -> None:
        _write(tmp_path, GENERATED, f'run("config", "{USER_NAME}", "{AUTHOR_ARGUMENT}")\n')

        assert find_violations(tmp_path) == [
            _expected(GENERATED, 1, KIND_CONFIG_CALL),
            _expected(GENERATED, 1, KIND_AUTHOR_ARGUMENT),
        ]


class TestAGeneratedFileThatWorksAroundAHook:
    @pytest.mark.parametrize("line", HOOK_BYPASS_CASES)
    def test_fails_with_the_fr3_message_and_no_allowlist_entry_for_the_kind(self, tmp_path: Path, line: str) -> None:
        _write(tmp_path, GENERATED, f"import os\n\n{line}\n")

        assert find_violations(tmp_path) == [_expected(GENERATED, 3, KIND_HOOK_BYPASS)]

    @pytest.mark.parametrize("relative", [*ALLOWED_FILES, *ALLOWED_LINES])
    def test_is_flagged_even_in_a_file_the_allowlist_excuses_for_identity(self, tmp_path: Path, relative: str) -> None:
        _write(tmp_path, relative, f'cmd = ["git", "commit", "{SKIP_HOOKS_FLAG}"]\n')

        assert find_violations(tmp_path) == [_expected(relative, 1, KIND_HOOK_BYPASS)]

    def test_the_allowlisted_line_with_a_hook_bypass_appended_is_flagged_for_both(self, tmp_path: Path) -> None:
        relative, allowed = next(iter(ALLOWED_LINES.items()))
        _write(tmp_path, relative, f"{allowed}  # {SKIP_HOOKS_FLAG}\n")

        assert find_violations(tmp_path) == [
            _expected(relative, 1, KIND_HOOK_BYPASS),
            _expected(relative, 1, KIND_CONFIG_CALL),
        ]


class TestTheAllowlist:
    @pytest.mark.parametrize("relative", ALLOWED_FILES)
    def test_an_allowlisted_file_may_set_an_identity(self, tmp_path: Path, relative: str) -> None:
        _write(tmp_path, relative, f'run_git("config", "{USER_NAME}", "A")\nenv = {{"{IDENTITY_ENV_KEYS[1]}": "x"}}\n')

        assert find_violations(tmp_path) == []

    def test_the_same_file_name_outside_the_allowlist_is_scanned(self, tmp_path: Path) -> None:
        _write(tmp_path, "tests/unit/git_identity.py", f'run_git("config", "{USER_NAME}", "A")\n')

        assert find_violations(tmp_path) == [_expected("tests/unit/git_identity.py", 1, KIND_CONFIG_CALL)]

    def test_only_the_allowlisted_line_of_the_release_workflow_file_is_excused(self, tmp_path: Path) -> None:
        relative, allowed = next(iter(ALLOWED_LINES.items()))
        _write(tmp_path, relative, f'ok = 1\n    {allowed}\nrun_git("config", "{USER_NAME}", "A")\n')

        assert find_violations(tmp_path) == [_expected(relative, 3, KIND_CONFIG_CALL)]

    def test_the_allowlisted_line_is_not_excused_in_any_other_file(self, tmp_path: Path) -> None:
        _, allowed = next(iter(ALLOWED_LINES.items()))
        _write(tmp_path, GENERATED, f"{allowed}\n")

        assert find_violations(tmp_path) == [_expected(GENERATED, 1, KIND_CONFIG_CALL)]

    def test_a_changed_allowlisted_line_is_flagged_again(self, tmp_path: Path) -> None:
        relative, allowed = next(iter(ALLOWED_LINES.items()))
        _write(tmp_path, relative, allowed.replace("{bot}", "{renamed}") + "\n")

        assert find_violations(tmp_path) == [_expected(relative, 1, KIND_CONFIG_CALL)]

    def test_an_empty_allowlist_flags_the_line_the_default_allowlist_excuses(self, tmp_path: Path) -> None:
        relative, allowed = next(iter(ALLOWED_LINES.items()))
        _write(tmp_path, relative, f"{allowed}\n")

        assert find_violations(tmp_path) == []
        assert find_violations(tmp_path, allowed_lines={}) == [_expected(relative, 1, KIND_CONFIG_CALL)]


class TestLinesThatAreNotIdentityChoices:
    @pytest.mark.parametrize("line", NEAR_MISS_LINES)
    def test_are_not_flagged(self, tmp_path: Path, line: str) -> None:
        _write(tmp_path, GENERATED, f"{line}\n")

        assert find_violations(tmp_path) == []

    def test_a_tree_with_no_python_files_has_no_violations(self, tmp_path: Path) -> None:
        _write(tmp_path, "tests/notes.txt", f'run_git("config", "{USER_NAME}", "A")\n')

        assert find_violations(tmp_path) == []


class TestAnUnreadableFile:
    def test_a_file_that_is_not_utf8_fails_naming_its_path(self, tmp_path: Path) -> None:
        target = tmp_path / "tests" / "unit" / "test_binary.py"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"\xff\xfe\x00 not utf-8")

        with pytest.raises(UnreadableTestFileError) as excinfo:
            find_violations(tmp_path)

        assert str(excinfo.value).startswith("tests/unit/test_binary.py cannot be read as UTF-8 text: ")

    def test_a_file_that_cannot_be_opened_fails_naming_its_path(self, tmp_path: Path) -> None:
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_dangling.py").symlink_to(tmp_path / "tests" / "missing-target")

        with pytest.raises(UnreadableTestFileError) as excinfo:
            find_violations(tmp_path)

        assert str(excinfo.value).startswith("tests/test_dangling.py cannot be read as UTF-8 text: ")

    def test_the_scan_assertion_fails_rather_than_skipping_an_unreadable_file(self, tmp_path: Path) -> None:
        _write(tmp_path, "tests/test_fine.py", "ok = 1\n")
        (tmp_path / "tests" / "test_bad.py").write_bytes(b"\x80")

        with pytest.raises(UnreadableTestFileError, match=re.escape("tests/test_bad.py")):
            assert_no_git_identity_outside_the_allowlist(tmp_path)
