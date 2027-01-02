"""Spec 2 FR-8 / FR-9 scanner wrapper: ``devbench.secret_scan`` against fake ``gitleaks`` scripts.

A fake ``gitleaks`` on a temporary ``PATH`` emits chosen exit codes, reports and stderr and records
the argv, standard input and the state of the ``-i`` directory it was given. No real scanner runs
here (the integration tests cover that), and no test holds a token-shaped literal.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, ClassVar

import pytest
from test_integration.conftest import fake_token

from devbench import secret_scan
from devbench.constants import GITLEAKS_VERSION, MIN_GIT_VERSION, SECRET_SCAN_TIMEOUT_SECONDS
from devbench.secret_scan import (
    Finding,
    SecretFindings,
    SecretScanError,
    SecretScanProblem,
    SecretScanUnavailable,
)

STDOUT_MARKER = "SCANNER-STDOUT-MARKER-7f3a"
STDERR_MARKER = "SCANNER-STDERR-MARKER-91bc"
DROPPED_VALUE = "DROPPED-FIELD-VALUE-5d2e"
SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40

FAKE_GITLEAKS = """#!{python}
import json
import os
import pathlib
import sys

here = pathlib.Path(__file__).resolve().parent
cfg = json.loads((here / "fake.json").read_text())
args = sys.argv[1:]
call = {{"argv": args}}
if args[0] == "version":
    with (here / "calls.jsonl").open("a") as fh:
        fh.write(json.dumps(call) + "\\n")
    sys.stdout.write(cfg.get("version_stdout", ""))
    sys.exit(cfg.get("version_rc", 0))

stdin_text = sys.stdin.read() if args[0] == "stdin" else None
call["stdin"] = stdin_text
ignore = args[args.index("-i") + 1] if "-i" in args else None
call["ignore_dir_is_empty_dir"] = bool(ignore) and os.path.isdir(ignore) and not os.listdir(ignore)
config = args[args.index("--config") + 1] if "--config" in args else None
call["config_exists"] = bool(config) and os.path.isfile(config)
call["env_keys"] = sorted(key for key in os.environ if key.startswith("GITLEAKS_"))
if args[0] == "git":
    source = args[-1]
    gitfile = os.path.join(source, ".git")
    call["source"] = source
    call["source_gitfile"] = open(gitfile).read() if os.path.isfile(gitfile) else None
    call["source_entries"] = sorted(os.listdir(source))
with (here / "calls.jsonl").open("a") as fh:
    fh.write(json.dumps(call) + "\\n")

report_path = args[args.index("--report-path") + 1] if "--report-path" in args else None
report = cfg.get("report", [])
spec = cfg.get("finding_at_needle")
if spec is not None and stdin_text is not None:
    line = next(i + 1 for i, text in enumerate(stdin_text.splitlines()) if spec["needle"] in text)
    report = [dict(spec["entry"], StartLine=line)]
if report_path and not cfg.get("report_missing", False):
    if cfg.get("report_hex") is not None:
        pathlib.Path(report_path).write_bytes(bytes.fromhex(cfg["report_hex"]))
    elif cfg.get("report_is_directory", False):
        pathlib.Path(report_path).mkdir()
    elif cfg.get("report_raw") is not None:
        pathlib.Path(report_path).write_text(cfg["report_raw"])
    else:
        pathlib.Path(report_path).write_text(json.dumps(report))
sys.stdout.write(cfg.get("stdout", ""))
sys.stderr.write(cfg.get("stderr", ""))
sys.exit(cfg.get("scan_rc", 0))
"""


def _entry(
    rule: str = "github-pat", file: str = "src/app.py", line: int | str = 12, commit: str = SHA_A, **extra: Any
) -> dict[str, Any]:
    """One raw gitleaks report entry, with the fields devbench must drop."""
    entry: dict[str, Any] = {
        "RuleID": rule,
        "Description": DROPPED_VALUE,
        "StartLine": line,
        "EndLine": line,
        "StartColumn": 1,
        "EndColumn": 9,
        "Match": DROPPED_VALUE,
        "Secret": DROPPED_VALUE,
        "File": file,
        "SymlinkFile": "",
        "Commit": commit,
        "Entropy": 4.5,
        "Author": DROPPED_VALUE,
        "Email": DROPPED_VALUE,
        "Date": "2026-01-01T00:00:00Z",
        "Message": DROPPED_VALUE,
        "Tags": [],
        "Fingerprint": DROPPED_VALUE,
    }
    entry.update(extra)
    return entry


class FakeScanner:
    """A configured fake ``gitleaks`` and the calls it recorded."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._config: dict[str, Any] = {"version_stdout": f"{GITLEAKS_VERSION}\n", "report": [], "scan_rc": 0}
        self.configure()

    def configure(self, **settings: Any) -> None:
        self._config.update(settings)
        (self.directory / "fake.json").write_text(json.dumps(self._config), encoding="utf-8")

    @property
    def calls(self) -> list[dict[str, Any]]:
        log = self.directory / "calls.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    @property
    def scan_calls(self) -> list[dict[str, Any]]:
        return [call for call in self.calls if call["argv"][0] != "version"]


@pytest.fixture(autouse=True)
def _fresh_scanner_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Forget the per-process verification before and after, and point the workspace at an empty directory."""
    secret_scan.verify_scanner.cache_clear()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(secret_scan, "WORKSPACE_ROOT", workspace)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    yield
    secret_scan.verify_scanner.cache_clear()


class _WithoutAGitRepository:
    """Base of the classes whose code never reads git state: the same fixture as the module's, without ``git init``.

    The credential sweep scans directories, files and an environment with ``gitleaks dir`` and ``gitleaks stdin``, and
    ``sweep_targets`` and ``running_checkout`` read paths and one TOML file, so a repository in the temporary
    directory changes nothing for them. Nothing else of the fixture differs; the classes that scan a repository keep
    the module's fixture.
    """

    @pytest.fixture(autouse=True)
    def _fresh_scanner_cache(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
        secret_scan.verify_scanner.cache_clear()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        monkeypatch.setattr(secret_scan, "WORKSPACE_ROOT", workspace)
        yield
        secret_scan.verify_scanner.cache_clear()


@pytest.fixture
def fake_gitleaks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeScanner:
    directory = tmp_path / "bin"
    directory.mkdir()
    script = directory / "gitleaks"
    script.write_text(FAKE_GITLEAKS.format(python=sys.executable), encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
    return FakeScanner(directory)


def _range_scan(repo: Path, *, expected: int = 2, boundary: tuple[str, ...] = (SHA_C,)) -> tuple[Finding, ...]:
    return secret_scan.scan_range(repo, SHA_A, boundary, expected_commits=expected)


def _flag_value(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


@pytest.mark.unit
class TestExceptionContract:
    def test_scan_problems_share_a_base_and_are_not_runtime_errors(self) -> None:
        for kind in (SecretScanUnavailable, SecretScanError):
            assert issubclass(kind, SecretScanProblem)
            assert not issubclass(kind, RuntimeError)
        assert not issubclass(SecretScanProblem, RuntimeError)

    def test_findings_are_neither_a_scan_problem_nor_a_runtime_error(self) -> None:
        assert not issubclass(SecretFindings, RuntimeError)
        assert not issubclass(SecretFindings, SecretScanProblem)

    def test_findings_exception_carries_the_findings_and_a_redacted_message(self) -> None:
        finding = Finding(rule_id="github-pat", file="a.py", line=3, commit=SHA_A, source="push-range")

        exc = SecretFindings((finding,), source="push-range")

        assert exc.findings == (finding,)
        assert exc.source == "push-range"
        assert "1 finding" in str(exc)
        assert "push-range" in str(exc)

    def test_findings_are_stored_as_an_immutable_tuple(self) -> None:
        finding = Finding(rule_id="r", file=None, line=1, commit=None, source="staged")

        exc = SecretFindings([finding], source="staged")

        assert isinstance(exc.findings, tuple)


@pytest.mark.unit
class TestVerifyScanner:
    @pytest.mark.parametrize(
        "printed", [f"{GITLEAKS_VERSION}\n", f"v{GITLEAKS_VERSION}\n", f"  {GITLEAKS_VERSION}  \n\n"]
    )
    def test_returns_the_binary_path_for_the_pinned_version(self, fake_gitleaks: FakeScanner, printed: str) -> None:
        fake_gitleaks.configure(version_stdout=printed)

        found = secret_scan.verify_scanner()

        assert found == fake_gitleaks.directory / "gitleaks"
        assert found.is_absolute()

    def test_names_the_pin_and_the_install_doc_when_the_binary_is_absent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        empty = tmp_path / "empty-path"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))

        with pytest.raises(SecretScanUnavailable) as raised:
            secret_scan.verify_scanner()

        message = str(raised.value)
        assert f"gitleaks {GITLEAKS_VERSION} is required before devbench can push" in message
        assert "not found on PATH" in message
        assert "docs/zero-to-ready.md" in message
        assert "make install-gitleaks" in message

    def test_reports_the_version_it_found_when_it_is_another_one(self, fake_gitleaks: FakeScanner) -> None:
        fake_gitleaks.configure(version_stdout="0.0.1\n")

        with pytest.raises(SecretScanUnavailable) as raised:
            secret_scan.verify_scanner()

        assert "found 0.0.1" in str(raised.value)
        assert GITLEAKS_VERSION in str(raised.value)
        assert "docs/zero-to-ready.md" in str(raised.value)

    def test_a_non_zero_version_exit_is_unavailable(self, fake_gitleaks: FakeScanner) -> None:
        fake_gitleaks.configure(version_rc=2)

        with pytest.raises(SecretScanUnavailable, match="exited with code 2"):
            secret_scan.verify_scanner()

    def test_a_version_timeout_is_unavailable(
        self, fake_gitleaks: FakeScanner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            secret_scan, "run_command", lambda *a, **k: (127, "", "gitleaks version: timed out after 10s")
        )

        with pytest.raises(SecretScanUnavailable, match="did not finish"):
            secret_scan.verify_scanner()

    def test_overlong_version_output_is_truncated_in_the_message(self, fake_gitleaks: FakeScanner) -> None:
        fake_gitleaks.configure(version_stdout="9" * 5000 + "\n")

        with pytest.raises(SecretScanUnavailable) as raised:
            secret_scan.verify_scanner()

        assert len(str(raised.value)) < 1500

    def test_the_verified_result_is_cached_for_the_process(self, fake_gitleaks: FakeScanner) -> None:
        first = secret_scan.verify_scanner()
        second = secret_scan.verify_scanner()

        assert first == second
        assert [call["argv"] for call in fake_gitleaks.calls] == [["version"]]

    def test_a_failed_verification_is_not_cached(self, fake_gitleaks: FakeScanner) -> None:
        fake_gitleaks.configure(version_stdout="0.0.1\n")
        with pytest.raises(SecretScanUnavailable):
            secret_scan.verify_scanner()

        fake_gitleaks.configure(version_stdout=f"{GITLEAKS_VERSION}\n")

        assert secret_scan.verify_scanner() == fake_gitleaks.directory / "gitleaks"


@pytest.mark.unit
class TestFixedFlags:
    """AC-37: every run carries the fixed flags, whichever scan it is."""

    @staticmethod
    def _assert_fixed_flags(call: dict[str, Any], rules: Path) -> None:
        argv = call["argv"]
        assert _flag_value(argv, "--config") == str(rules)
        assert "-i" in argv
        assert call["ignore_dir_is_empty_dir"] is True
        assert call["config_exists"] is True
        for flag in ("--ignore-gitleaks-allow", "--redact", "--no-banner", "--no-color"):
            assert flag in argv
        assert _flag_value(argv, "--exit-code") == "3"
        assert _flag_value(argv, "--report-format") == "json"
        assert _flag_value(argv, "--log-level") == "info"
        assert _flag_value(argv, "--timeout") == str(SECRET_SCAN_TIMEOUT_SECONDS)
        assert "--report-path" in argv

    def test_range_scan_argv(self, fake_gitleaks: FakeScanner, tmp_path: Path) -> None:
        fake_gitleaks.configure(stderr="INF 2 commits scanned.\n")

        _range_scan(tmp_path, boundary=(SHA_B, SHA_C))

        (call,) = fake_gitleaks.scan_calls
        assert call["argv"][0] == "git"
        self._assert_fixed_flags(call, secret_scan.PACKAGED_RULES_PATH)
        assert f"--log-opts={SHA_A} --not {SHA_B} {SHA_C}" in call["argv"]

    def test_range_scan_without_a_boundary_scans_the_whole_source(
        self, fake_gitleaks: FakeScanner, tmp_path: Path
    ) -> None:
        fake_gitleaks.configure(stderr="INF 3 commits scanned.\n")

        _range_scan(tmp_path, expected=3, boundary=())

        (call,) = fake_gitleaks.scan_calls
        assert f"--log-opts={SHA_A}" in call["argv"]
        assert not any(arg.startswith("--log-opts=") and "--not" in arg for arg in call["argv"])

    def test_staged_scan_argv(self, fake_gitleaks: FakeScanner, tmp_path: Path) -> None:
        secret_scan.scan_staged(tmp_path)

        (call,) = fake_gitleaks.scan_calls
        self._assert_fixed_flags(call, secret_scan.PACKAGED_RULES_PATH)
        assert call["argv"][0] == "git"
        assert "--pre-commit" in call["argv"]
        assert "--staged" in call["argv"]

    def test_text_scan_argv_and_input(self, fake_gitleaks: FakeScanner) -> None:
        secret_scan.scan_text("hello\nworld\n", source="pr-text")

        (call,) = fake_gitleaks.scan_calls
        assert call["argv"][0] == "stdin"
        self._assert_fixed_flags(call, secret_scan.PACKAGED_RULES_PATH)
        assert call["stdin"] == "hello\nworld\n"

    def test_an_explicit_timeout_reaches_the_scanner(self, fake_gitleaks: FakeScanner, tmp_path: Path) -> None:
        secret_scan.scan_staged(tmp_path, timeout=7)

        (call,) = fake_gitleaks.scan_calls
        assert _flag_value(call["argv"], "--timeout") == "7"

    def test_the_empty_ignore_directory_and_report_are_removed_afterwards(
        self, fake_gitleaks: FakeScanner, tmp_path: Path
    ) -> None:
        secret_scan.scan_staged(tmp_path)

        (call,) = fake_gitleaks.scan_calls
        assert not Path(_flag_value(call["argv"], "-i")).exists()
        assert not Path(_flag_value(call["argv"], "--report-path")).exists()


@pytest.mark.unit
class TestNeutralSource:
    """gitleaks reads ``<source>/.gitleaksignore`` whatever ``-i`` says, so it is never given the repo itself."""

    @pytest.mark.parametrize("kind", ["range", "staged"])
    def test_a_repository_scan_reads_a_view_that_holds_only_a_gitfile(
        self, fake_gitleaks: FakeScanner, tmp_path: Path, kind: str
    ) -> None:
        (tmp_path / ".gitleaksignore").write_text("anything\n", encoding="utf-8")
        fake_gitleaks.configure(stderr="INF 1 commits scanned.\n")

        if kind == "range":
            _range_scan(tmp_path, expected=1)
        else:
            secret_scan.scan_staged(tmp_path)

        (call,) = fake_gitleaks.scan_calls
        assert call["source"] != str(tmp_path)
        assert call["source_entries"] == [".git"]
        assert call["source_gitfile"] == f"gitdir: {(tmp_path / '.git').resolve()}\n"
        assert not Path(call["source"]).exists()

    def test_text_scans_have_no_repository_argument(self, fake_gitleaks: FakeScanner) -> None:
        secret_scan.scan_text("hello\n", source="pr-text")

        (call,) = fake_gitleaks.scan_calls
        assert "source" not in call

    def test_a_directory_with_no_git_directory_is_a_scan_error(
        self, fake_gitleaks: FakeScanner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plain = tmp_path / "workspace" / "not-a-repo"
        plain.mkdir()
        real = secret_scan.run_command

        def no_git_directory(cmd: list[str], *args: Any, **kwargs: Any) -> tuple[int, str, str]:
            if cmd[:2] == ["git", "rev-parse"]:
                return (128, "", "fatal: not a git repository")
            return real(cmd, *args, **kwargs)

        monkeypatch.setattr(secret_scan, "run_command", no_git_directory)

        with pytest.raises(SecretScanError, match="git directory cannot be found"):
            secret_scan.scan_staged(plain)

    def test_gitleaks_environment_variables_do_not_reach_the_scanner(
        self, fake_gitleaks: FakeScanner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GITLEAKS_CONFIG", "/elsewhere/rules.toml")
        monkeypatch.setenv("GITLEAKS_BASELINE_PATH", "/elsewhere/baseline.json")

        secret_scan.scan_staged(tmp_path)

        (call,) = fake_gitleaks.scan_calls
        assert call["env_keys"] == []


@pytest.mark.unit
class TestRules:
    def test_the_packaged_rules_hold_only_a_title_and_the_default_extension(self) -> None:
        import tomllib

        parsed = tomllib.loads(secret_scan.PACKAGED_RULES_PATH.read_text(encoding="utf-8"))

        assert parsed == {"title": "devbench", "extend": {"useDefault": True}}

    def test_an_operator_rules_file_with_use_default_replaces_the_packaged_rules(
        self, fake_gitleaks: FakeScanner, tmp_path: Path
    ) -> None:
        operator = secret_scan.WORKSPACE_ROOT / "backlog" / "config" / "gitleaks.toml"
        operator.parent.mkdir(parents=True)
        operator.write_text('title = "ours"\n[extend]\nuseDefault = true\n\n[[rules]]\nid = "x"\n', encoding="utf-8")

        secret_scan.scan_staged(tmp_path)

        (call,) = fake_gitleaks.scan_calls
        assert _flag_value(call["argv"], "--config") == str(operator)

    def test_an_empty_operator_rules_file_is_the_sandbox_placeholder_and_the_packaged_rules_apply(
        self, fake_gitleaks: FakeScanner, tmp_path: Path
    ) -> None:
        operator = secret_scan.WORKSPACE_ROOT / "backlog" / "config" / "gitleaks.toml"
        operator.parent.mkdir(parents=True)
        operator.write_bytes(b"")

        secret_scan.scan_staged(tmp_path)

        (call,) = fake_gitleaks.scan_calls
        assert _flag_value(call["argv"], "--config") == str(secret_scan.PACKAGED_RULES_PATH)

    @pytest.mark.parametrize(
        "content",
        [
            'title = "ours"\n',
            "[extend]\nuseDefault = false\n",
            '[extend]\npath = "other.toml"\n',
            "useDefault = true\n",
            '[extend]\nuseDefault = "true"\n',
            "# nothing here\n",
            "\n",
        ],
        ids=[
            "no-extend",
            "use-default-false",
            "extend-without-use-default",
            "top-level-use-default",
            "string-value",
            "comment-only",
            "blank-line",
        ],
    )
    def test_an_operator_rules_file_without_use_default_is_refused(
        self, fake_gitleaks: FakeScanner, tmp_path: Path, content: str
    ) -> None:
        operator = secret_scan.WORKSPACE_ROOT / "backlog" / "config" / "gitleaks.toml"
        operator.parent.mkdir(parents=True)
        operator.write_text(content, encoding="utf-8")

        with pytest.raises(SecretScanUnavailable) as raised:
            secret_scan.scan_staged(tmp_path)

        assert "useDefault = true" in str(raised.value)
        assert str(operator) in str(raised.value)
        assert fake_gitleaks.scan_calls == []

    def test_an_operator_rules_file_that_is_not_utf8_is_refused(
        self, fake_gitleaks: FakeScanner, tmp_path: Path
    ) -> None:
        operator = secret_scan.WORKSPACE_ROOT / "backlog" / "config" / "gitleaks.toml"
        operator.parent.mkdir(parents=True)
        operator.write_bytes(b"\xff\xfe\x00\xff")

        with pytest.raises(SecretScanUnavailable, match="cannot read the operator rules") as raised:
            secret_scan.scan_staged(tmp_path)

        assert str(operator) in str(raised.value)
        assert fake_gitleaks.scan_calls == []

    def test_an_unparseable_operator_rules_file_is_refused(self, fake_gitleaks: FakeScanner, tmp_path: Path) -> None:
        operator = secret_scan.WORKSPACE_ROOT / "backlog" / "config" / "gitleaks.toml"
        operator.parent.mkdir(parents=True)
        operator.write_text("this is = not = toml [", encoding="utf-8")

        with pytest.raises(SecretScanUnavailable, match="not valid TOML"):
            secret_scan.scan_staged(tmp_path)

    def test_a_missing_packaged_rules_file_is_unavailable(
        self, fake_gitleaks: FakeScanner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(secret_scan, "PACKAGED_RULES_PATH", tmp_path / "absent.toml")

        with pytest.raises(SecretScanUnavailable, match="packaged rules"):
            secret_scan.scan_staged(tmp_path)


@pytest.mark.unit
class TestScannerProblems:
    """AC-36: every doubt is a SecretScanError that carries no scanner output."""

    def _configure(self, fake: FakeScanner, **settings: Any) -> None:
        fake.configure(stdout=STDOUT_MARKER, **settings)

    @pytest.mark.parametrize(
        ("settings", "reason"),
        [
            pytest.param(
                {"scan_rc": 1, "stderr": f"ERR {STDERR_MARKER}"}, "exited with unexpected code 1", id="exit-1"
            ),
            pytest.param(
                {"scan_rc": 2, "stderr": f"ERR {STDERR_MARKER}"}, "exited with unexpected code 2", id="exit-2"
            ),
            pytest.param(
                {"scan_rc": 0, "report": [_entry()], "stderr": "INF 2 commits scanned.\n"},
                "exit 0 with a non-empty report",
                id="exit-0-with-report",
            ),
            pytest.param(
                {"scan_rc": 3, "report": [], "stderr": "INF 2 commits scanned.\n"},
                "exit 3 with an empty report",
                id="exit-3-empty-report",
            ),
            pytest.param(
                {"scan_rc": 0, "report_raw": f"not json {STDERR_MARKER}", "stderr": "INF 2 commits scanned.\n"},
                "report is not valid JSON",
                id="unreadable-json",
            ),
            pytest.param(
                {"scan_rc": 0, "report_raw": "{}", "stderr": "INF 2 commits scanned.\n"},
                "report is not a JSON list",
                id="report-not-a-list",
            ),
            pytest.param(
                {"scan_rc": 0, "report_missing": True, "stderr": "INF 2 commits scanned.\n"},
                "report file is missing",
                id="report-missing",
            ),
            pytest.param(
                {"scan_rc": 3, "report": [{"File": "a.py"}], "stderr": "INF 2 commits scanned.\n"},
                "report entry is malformed",
                id="malformed-entry",
            ),
            pytest.param(
                {"scan_rc": 3, "report": [["not", "a", "dict"]], "stderr": "INF 2 commits scanned.\n"},
                "report entry is malformed",
                id="entry-not-an-object",
            ),
            pytest.param(
                {"scan_rc": 3, "report": [_entry(line="twelve")], "stderr": "INF 2 commits scanned.\n"},
                "report entry is malformed",
                id="line-not-an-int",
            ),
            pytest.param(
                {"scan_rc": 0, "stderr": f"INF scanned {STDERR_MARKER}\n"}, "no commit-count line", id="no-count-line"
            ),
            pytest.param(
                {"scan_rc": 0, "stderr": "INF 5 commits scanned.\n"},
                "scanned 5 commit(s) but 2 were expected",
                id="count-mismatch",
            ),
            pytest.param(
                {"scan_rc": 0, "stderr": "INF 0 commits scanned.\n"},
                "scanned 0 commit(s) but 2 were expected",
                id="zero-commits-fail-open",
            ),
            pytest.param(
                {"scan_rc": 0, "stderr": "INF 2 commits scanned.\nINF 2 commits scanned.\n"},
                "more than one commit-count line",
                id="two-count-lines",
            ),
            pytest.param(
                {"scan_rc": 0, "report_hex": "fffe00ff", "stderr": "INF 2 commits scanned.\n"},
                "report file cannot be read",
                id="report-not-utf8",
            ),
            pytest.param(
                {"scan_rc": 0, "report_is_directory": True, "stderr": "INF 2 commits scanned.\n"},
                "report file cannot be read",
                id="report-is-a-directory",
            ),
            pytest.param(
                {"scan_rc": 3, "report": [_entry(File=7)], "stderr": "INF 2 commits scanned.\n"},
                "report entry is malformed",
                id="file-not-a-string",
            ),
            pytest.param(
                {"scan_rc": 3, "report": [_entry(Commit=["x"])], "stderr": "INF 2 commits scanned.\n"},
                "report entry is malformed",
                id="commit-not-a-string",
            ),
        ],
    )
    def test_range_scan_problem_raises_a_scan_error_without_scanner_output(
        self, fake_gitleaks: FakeScanner, tmp_path: Path, settings: dict[str, Any], reason: str
    ) -> None:
        self._configure(fake_gitleaks, **settings)

        with pytest.raises(SecretScanError) as raised:
            _range_scan(tmp_path)

        assert reason in str(raised.value)
        for marker in (STDOUT_MARKER, STDERR_MARKER, DROPPED_VALUE):
            assert marker not in str(raised.value)

    @pytest.mark.parametrize(
        ("src", "boundary", "role"),
        [
            pytest.param("HEAD", (SHA_C,), "push source", id="source-is-a-name"),
            pytest.param("--all", (SHA_C,), "push source", id="source-is-an-option"),
            pytest.param(SHA_A[:12], (SHA_C,), "push source", id="source-is-abbreviated"),
            pytest.param(SHA_A, ("main",), "range boundary", id="boundary-is-a-name"),
            pytest.param(SHA_A, (SHA_C, f"{SHA_B} --all"), "range boundary", id="boundary-smuggles-an-option"),
        ],
    )
    def test_a_range_endpoint_that_is_not_a_full_commit_id_is_refused_before_any_scan(
        self, fake_gitleaks: FakeScanner, tmp_path: Path, src: str, boundary: tuple[str, ...], role: str
    ) -> None:
        with pytest.raises(SecretScanError, match=f"the {role} is not a full commit id"):
            secret_scan.scan_range(tmp_path, src, boundary, expected_commits=1)

        assert fake_gitleaks.scan_calls == []

    def test_a_scanner_timeout_is_a_scan_error(
        self, fake_gitleaks: FakeScanner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        verified = secret_scan.verify_scanner()
        assert verified.exists()
        real = secret_scan.run_command

        def scan_times_out(cmd: list[str], *args: Any, **kwargs: Any) -> tuple[int, str, str]:
            if cmd[:2] == [str(verified), "git"]:
                return (127, "", f"gitleaks git: timed out after 5s {STDERR_MARKER}")
            return real(cmd, *args, **kwargs)

        monkeypatch.setattr(secret_scan, "run_command", scan_times_out)

        with pytest.raises(SecretScanError) as raised:
            _range_scan(tmp_path)

        assert "timed out or could not start" in str(raised.value)
        assert STDERR_MARKER not in str(raised.value)

    def test_staged_and_text_scans_do_not_require_a_commit_count(
        self, fake_gitleaks: FakeScanner, tmp_path: Path
    ) -> None:
        fake_gitleaks.configure(stderr="INF 0 commits scanned.\n")

        assert secret_scan.scan_staged(tmp_path) == ()
        assert secret_scan.scan_text("plain text\n", source="pr-text") == ()

    def test_a_missing_scanner_during_a_scan_is_unavailable_not_a_finding(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        empty = tmp_path / "empty-path"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))

        with pytest.raises(SecretScanUnavailable):
            secret_scan.scan_staged(tmp_path)


@pytest.mark.unit
class TestFindingReduction:
    def test_range_findings_keep_only_rule_file_line_commit_and_source(
        self, fake_gitleaks: FakeScanner, tmp_path: Path
    ) -> None:
        fake_gitleaks.configure(
            scan_rc=3,
            report=[
                _entry(rule="github-pat", file="src/a.py", line=12, commit=SHA_A),
                _entry(rule="generic-api-key", file="b.txt", line=2, commit=SHA_B),
            ],
            stderr="INF 2 commits scanned.\n",
        )

        findings = _range_scan(tmp_path)

        assert findings == (
            Finding(rule_id="github-pat", file="src/a.py", line=12, commit=SHA_A, source="push-range"),
            Finding(rule_id="generic-api-key", file="b.txt", line=2, commit=SHA_B, source="push-range"),
        )
        assert DROPPED_VALUE not in repr(findings)
        assert set(Finding.__dataclass_fields__) == {"rule_id", "file", "line", "commit", "source"}

    def test_a_clean_range_scan_returns_no_findings(self, fake_gitleaks: FakeScanner, tmp_path: Path) -> None:
        fake_gitleaks.configure(stderr="INF 2 commits scanned.\n")

        assert _range_scan(tmp_path) == ()

    def test_a_singular_commit_count_line_is_accepted(self, fake_gitleaks: FakeScanner, tmp_path: Path) -> None:
        fake_gitleaks.configure(stderr="INF 1 commit scanned.\n")

        assert _range_scan(tmp_path, expected=1) == ()

    def test_staged_findings_have_no_commit(self, fake_gitleaks: FakeScanner, tmp_path: Path) -> None:
        fake_gitleaks.configure(scan_rc=3, report=[_entry(file="d.py", line=4, commit="")])

        findings = secret_scan.scan_staged(tmp_path)

        assert findings == (Finding(rule_id="github-pat", file="d.py", line=4, commit=None, source="staged"),)

    def test_text_findings_have_neither_file_nor_commit(self, fake_gitleaks: FakeScanner) -> None:
        fake_gitleaks.configure(scan_rc=3, report=[_entry(file="", line=2, commit="")])

        findings = secret_scan.scan_text("one\ntwo\n", source="pr-text")

        assert findings == (Finding(rule_id="github-pat", file=None, line=2, commit=None, source="pr-text"),)

    def test_commit_message_findings_map_back_to_their_commit_by_line(self, fake_gitleaks: FakeScanner) -> None:
        fake_gitleaks.configure(
            scan_rc=3, finding_at_needle={"needle": "NEEDLE-IN-SECOND", "entry": _entry(file="", commit="")}
        )
        commits = [
            (SHA_A, "first subject\n\nfirst body"),
            (SHA_B, "second subject\n\nNEEDLE-IN-SECOND body"),
            (SHA_C, "third"),
        ]

        findings = secret_scan.scan_commit_messages(commits)

        assert findings == (
            Finding(rule_id="github-pat", file=None, line=findings[0].line, commit=SHA_B, source="commit-message"),
        )
        (call,) = fake_gitleaks.scan_calls
        assert call["argv"][0] == "stdin"
        for _, message in commits:
            assert message in call["stdin"]

    def test_the_first_commit_message_maps_to_the_first_commit(self, fake_gitleaks: FakeScanner) -> None:
        fake_gitleaks.configure(scan_rc=3, finding_at_needle={"needle": "NEEDLE", "entry": _entry(file="", commit="")})

        findings = secret_scan.scan_commit_messages([(SHA_A, "NEEDLE here"), (SHA_B, "clean")])

        assert [finding.commit for finding in findings] == [SHA_A]

    def test_no_commit_messages_means_no_scan(self, fake_gitleaks: FakeScanner) -> None:
        assert secret_scan.scan_commit_messages([]) == ()
        assert fake_gitleaks.calls == []

    def test_a_message_finding_before_the_first_marker_is_a_scan_error(self, fake_gitleaks: FakeScanner) -> None:
        fake_gitleaks.configure(scan_rc=3, report=[_entry(file="", line=0, commit="")])

        with pytest.raises(SecretScanError, match="outside every commit message"):
            secret_scan.scan_commit_messages([(SHA_A, "x")])


@pytest.mark.unit
class TestFormatFindings:
    def test_lists_rule_file_line_and_short_commit(self) -> None:
        findings = (
            Finding("github-pat", "src/a.py", 12, SHA_A, "push-range"),
            Finding("generic-api-key", None, 2, SHA_B, "commit-message"),
            Finding("aws-access-token", "c.py", 7, None, "staged"),
        )

        text = secret_scan.format_findings(findings, limit=20)

        assert text == "github-pat src/a.py:12 @aaaaaaa; generic-api-key line 2 @bbbbbbb; aws-access-token c.py:7"

    def test_caps_the_list_and_counts_the_remainder(self) -> None:
        findings = tuple(Finding(f"rule-{i}", "f.py", i, None, "staged") for i in range(1, 8))

        text = secret_scan.format_findings(findings, limit=3)

        assert text == "rule-1 f.py:1; rule-2 f.py:2; rule-3 f.py:3; and 4 more"

    def test_an_exact_fit_has_no_remainder_note(self) -> None:
        findings = tuple(Finding(f"rule-{i}", "f.py", i, None, "staged") for i in range(1, 4))

        assert "more" not in secret_scan.format_findings(findings, limit=3)

    def test_the_default_limit_is_the_display_constant(self) -> None:
        from devbench.constants import SECRET_FINDINGS_DISPLAY_LIMIT

        findings = tuple(Finding("r", "f.py", i, None, "staged") for i in range(SECRET_FINDINGS_DISPLAY_LIMIT + 5))

        assert secret_scan.format_findings(findings).endswith("and 5 more")


@pytest.mark.unit
class TestPreflightErrors:
    @staticmethod
    def _stub_git_version(monkeypatch: pytest.MonkeyPatch, output: str, rc: int = 0) -> None:
        real = secret_scan.run_command

        def fake(cmd: list[str], *args: Any, **kwargs: Any) -> tuple[int, str, str]:
            if cmd[:2] == ["git", "--version"]:
                return rc, output, ""
            return real(cmd, *args, **kwargs)

        monkeypatch.setattr(secret_scan, "run_command", fake)

    def test_no_errors_with_the_pinned_scanner_and_a_new_enough_git(
        self, fake_gitleaks: FakeScanner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub_git_version(monkeypatch, "git version 2.50.1 (Apple Git-155)\n")

        assert secret_scan.preflight_errors() == []

    @pytest.mark.parametrize("version", [f"{MIN_GIT_VERSION[0]}.{MIN_GIT_VERSION[1]}.0", f"{MIN_GIT_VERSION[0] + 1}.0"])
    def test_the_minimum_git_version_and_newer_pass(
        self, fake_gitleaks: FakeScanner, monkeypatch: pytest.MonkeyPatch, version: str
    ) -> None:
        self._stub_git_version(monkeypatch, f"git version {version}\n")

        assert secret_scan.preflight_errors() == []

    @pytest.mark.parametrize("version", ["2.43.9", "1.9.0", "2.4.0"])
    def test_an_older_git_is_reported_with_the_version_found(
        self, fake_gitleaks: FakeScanner, monkeypatch: pytest.MonkeyPatch, version: str
    ) -> None:
        self._stub_git_version(monkeypatch, f"git version {version}\n")

        (error,) = secret_scan.preflight_errors()

        required = f"{MIN_GIT_VERSION[0]}.{MIN_GIT_VERSION[1]}"
        assert error == (
            f"git {required} or later is required (found {version}); upgrade git; see docs/zero-to-ready.md."
        )

    @pytest.mark.parametrize(("output", "rc"), [("not a version line\n", 0), ("", 0), ("git version 2.50.1\n", 1)])
    def test_an_unreadable_git_version_is_reported(
        self, fake_gitleaks: FakeScanner, monkeypatch: pytest.MonkeyPatch, output: str, rc: int
    ) -> None:
        self._stub_git_version(monkeypatch, output, rc)

        (error,) = secret_scan.preflight_errors()

        required = f"{MIN_GIT_VERSION[0]}.{MIN_GIT_VERSION[1]}"
        assert error == (
            f"git {required} or later is required (found an unknown version: could not read 'git --version'); "
            "upgrade git; see docs/zero-to-ready.md."
        )

    def test_a_missing_scanner_and_an_old_git_are_both_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        empty = tmp_path / "empty-path"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))
        self._stub_git_version(monkeypatch, "git version 2.30.0\n")

        errors = secret_scan.preflight_errors()

        assert len(errors) == 2
        assert errors[0].startswith(f"secret scanner: gitleaks {GITLEAKS_VERSION} is required before devbench can push")
        assert errors[1].startswith("git 2.44 or later is required")

    def test_invalid_operator_rules_are_reported(
        self, fake_gitleaks: FakeScanner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub_git_version(monkeypatch, "git version 2.50.1\n")
        operator = secret_scan.WORKSPACE_ROOT / "backlog" / "config" / "gitleaks.toml"
        operator.parent.mkdir(parents=True)
        operator.write_text('title = "ours"\n', encoding="utf-8")

        (error,) = secret_scan.preflight_errors()

        assert "useDefault = true" in error


@pytest.mark.unit
class TestSourceContract:
    """AC-31: the module reads the single pin and holds no version of its own."""

    SOURCE = Path(secret_scan.__file__).read_text(encoding="utf-8")

    def test_the_pin_is_imported_from_constants(self) -> None:
        assert re.search(r"from devbench\.constants import[^)]*\bGITLEAKS_VERSION\b", self.SOURCE, re.DOTALL)
        assert secret_scan.GITLEAKS_VERSION == GITLEAKS_VERSION

    def test_no_second_version_literal_is_defined(self) -> None:
        assert re.findall(r"\d+\.\d+\.\d+", self.SOURCE) == []
        assert GITLEAKS_VERSION not in self.SOURCE.replace("GITLEAKS_VERSION", "")

    def test_gitleaks_is_run_only_through_run_command(self) -> None:
        assert "subprocess" not in self.SOURCE

    def test_gitleaks_is_never_selected_by_environment_or_config(self) -> None:
        assert "getenv" not in self.SOURCE
        assert "environ.get" not in self.SOURCE
        assert "environ[" not in self.SOURCE
        assert 'shutil.which("gitleaks")' in self.SOURCE


@pytest.mark.unit
class TestObjectIdPattern:
    """DRY: one full-object-id pattern, defined here and imported by the push gate."""

    GIT_OPS_SOURCE = (Path(secret_scan.__file__).parent / "github" / "git_ops.py").read_text(encoding="utf-8")
    OBJECT_ID_FRAGMENT = "{40}"

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("a" * 40, True),
            ("0123456789abcdef" * 4, True),
            ("a" * 39, False),
            ("a" * 41, False),
            ("A" * 40, False),
            ("g" * 40, False),
            (f"{'a' * 40}\n", False),
            (f"--all {'a' * 40}", False),
            ("", False),
        ],
    )
    def test_the_pattern_accepts_only_a_full_lowercase_object_id(self, value: str, expected: bool) -> None:
        assert bool(secret_scan.OBJECT_ID_RE.match(value)) is expected

    def test_the_pattern_is_defined_once_in_the_scanner_module(self) -> None:
        assert TestSourceContract.SOURCE.count(self.OBJECT_ID_FRAGMENT) == 1

    def test_the_push_gate_defines_no_object_id_pattern_of_its_own(self) -> None:
        assert self.OBJECT_ID_FRAGMENT not in self.GIT_OPS_SOURCE
        assert "secret_scan.OBJECT_ID_RE" in self.GIT_OPS_SOURCE


@pytest.mark.unit
class TestScanTimeoutDefault:
    def test_the_default_timeout_is_the_secret_scan_constant(
        self, fake_gitleaks: FakeScanner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: dict[str, Any] = {}
        real: Callable[..., tuple[int, str, str]] = secret_scan.run_command

        def spy(cmd: list[str], *args: Any, **kwargs: Any) -> tuple[int, str, str]:
            if cmd[1:2] == ["git"]:
                captured["timeout"] = kwargs.get("timeout")
            return real(cmd, *args, **kwargs)

        monkeypatch.setattr(secret_scan, "run_command", spy)

        secret_scan.scan_staged(tmp_path)

        assert captured["timeout"] == SECRET_SCAN_TIMEOUT_SECONDS


# ---------------------------------------------------------------------------
# The credential sweep (spec 2 FR-16): the real pinned scanner over synthetic trees
# ---------------------------------------------------------------------------

AWS_KEY_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"


def _aws_key() -> str:
    """An AWS access key id shape, built at runtime so no token-shaped literal is committed."""
    import random

    rng = random.Random(5)
    return "AKIA" + "".join(rng.choice(AWS_KEY_ALPHABET) for _ in range(16))


class _Home:
    """A temporary home directory and workspace for one sweep, with the hidden list of that home."""

    def __init__(self, base: Path) -> None:
        from devbench import agent_sandbox

        self.home = base.resolve() / "home"
        self.workspace = base.resolve() / "work"
        self.checkout = base.resolve() / "checkout"
        for directory in (self.home, self.workspace, self.checkout):
            directory.mkdir(parents=True)
        self.hidden = agent_sandbox.hidden_read_paths(self.home, {})

    def sweep(
        self, *, roots: list[Path] | None = None, environment: dict[str, str] | None = None
    ) -> tuple[Finding, ...]:
        return secret_scan.sweep_agent_readable(
            roots=[self.workspace, self.checkout] if roots is None else roots,
            home=self.home,
            hidden=self.hidden,
            environment=environment or {},
        )

    def write(self, path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path


@pytest.fixture
def sandbox_home(tmp_path: Path) -> _Home:
    return _Home(tmp_path)


def _located(findings: tuple[Finding, ...]) -> list[tuple[str, str]]:
    return [(finding.file or "", finding.rule_id) for finding in findings]


@pytest.mark.unit
class TestAgentCredentialSweep(_WithoutAGitRepository):
    """A GitHub token anywhere an agent can read is a finding that names the path or variable, never the value."""

    TOKEN = fake_token(seed=21)

    def test_a_token_in_each_readable_place_is_found_by_its_absolute_path_and_rule_and_a_hidden_neighbour_is_not(
        self, sandbox_home: _Home, tmp_path: Path
    ) -> None:
        """One sweep over every place an agent can read: an untracked file of a checkout (whose own ``.gitleaks.toml``
        allows everything and changes nothing), an ignored file of the workspace, two dotfiles of the home directory,
        a dotfile that is a link (found by the file it points at) and a file of ``~/.config``. A token beside them in
        ``~/.config/gh`` is not reported."""
        base = tmp_path.resolve()
        planted = [
            sandbox_home.write(base / "checkout/src/untracked.env", f"KEY={self.TOKEN}\n"),
            sandbox_home.write(base / "work/ignored/secrets.env", f"KEY={self.TOKEN}\n"),
            sandbox_home.write(base / "home/.npmrc", f"KEY={self.TOKEN}\n"),
            sandbox_home.write(base / "home/.bashrc", f"KEY={self.TOKEN}\n"),
            sandbox_home.write(base / "home/.config/tool/settings.toml", f"KEY={self.TOKEN}\n"),
            sandbox_home.write(base / "dotfiles/profile", f"KEY={self.TOKEN}\n"),
        ]
        (sandbox_home.home / ".profile").symlink_to(planted[-1])
        sandbox_home.write(sandbox_home.workspace / ".gitignore", "ignored/\n")
        allow_everything = "[extend]\nuseDefault = true\n[[allowlists]]\npaths = ['''.*''']\n"
        sandbox_home.write(sandbox_home.checkout / ".gitleaks.toml", allow_everything)
        sandbox_home.write(base / "home/.config/gh/hosts.yml", f"KEY={self.TOKEN}\n")

        findings = sandbox_home.sweep()

        assert sorted(_located(findings)) == sorted((str(place), "github-pat") for place in planted)
        assert {finding.line for finding in findings} == {1}
        assert {finding.source for finding in findings} == {secret_scan.SOURCE_AGENT_SWEEP}
        assert {finding.commit for finding in findings} == {None}
        assert self.TOKEN not in repr(findings)

    def test_a_token_in_an_environment_variable_is_found_by_its_name_and_a_newline_does_not_shift_it(
        self, sandbox_home: _Home
    ) -> None:
        """The AWS-format key in ``AWS_KEY`` is a finding of the scanner (the control shows it), but it is not a GitHub
        credential, so only the variable that holds the GitHub-shaped token is named."""
        environment = {
            "PATH": "/usr/bin",
            "AAA": "first\nsecond\nthird",
            "AWS_KEY": f"AWS_ACCESS_KEY_ID={_aws_key()}",
            "MY_SERVICE_KEY": self.TOKEN,
            "ZED": "z",
        }
        control = secret_scan._execute(
            "stdin",
            [],
            source_repo=None,
            input_text=f"AWS_KEY={environment['AWS_KEY']}\n",
            timeout=None,
            expected_commits=None,
        )
        assert [entry.rule_id for entry in control] == ["aws-access-token"], "the scanner does report the key"

        findings = sandbox_home.sweep(roots=[], environment=environment)

        assert _located(findings) == [("ENV:MY_SERVICE_KEY", "github-pat")]
        assert self.TOKEN not in repr(findings)

    def test_a_token_in_a_hidden_location_does_not_block(self, sandbox_home: _Home, tmp_path: Path) -> None:
        for relative in (
            "home/.gh_token_env",
            "home/.config/gh/hosts.yml",
            "home/.git-credentials",
            "home/.netrc",
            "home/.ssh/id_example",
            "home/.docker/config.json",
            "home/.local/share/gh/state",
        ):
            sandbox_home.write(tmp_path.resolve() / relative, f"KEY={self.TOKEN}\n")

        assert sandbox_home.sweep(roots=[sandbox_home.home / ".local", sandbox_home.checkout]) == ()

    def test_the_token_file_named_by_the_environment_is_not_scanned_when_it_is_hidden(
        self, sandbox_home: _Home, tmp_path: Path
    ) -> None:
        from devbench import agent_sandbox

        token_file = sandbox_home.write(tmp_path.resolve() / "secrets" / "gh_token", f"{self.TOKEN}\n")
        hidden = agent_sandbox.hidden_read_paths(sandbox_home.home, {"DEVBENCH_GH_TOKEN_FILE": str(token_file)})

        findings = secret_scan.sweep_agent_readable(
            roots=[token_file.parent], home=sandbox_home.home, hidden=hidden, environment={}
        )

        assert findings == ()

    def test_what_is_not_a_github_credential_or_not_readable_by_agents_does_not_block(
        self, sandbox_home: _Home, tmp_path: Path
    ) -> None:
        """One sweep over a checkout holding an AWS key (the scanner does report it, but it is not a ``github-*`` rule),
        a link to a folder outside the tree with a token (not followed), and a ``.gitleaksignore`` that is not UTF-8
        (read without failing); a home with a token in a file whose name does not start with a dot; a root inside a
        hidden location; and a root that does not exist."""
        planted = sandbox_home.write(sandbox_home.checkout / "aws.env", f"AWS_ACCESS_KEY_ID={_aws_key()}\n")
        control = secret_scan._execute(
            "dir", [str(planted)], source_repo=None, input_text=None, timeout=None, expected_commits=None
        )
        assert [entry.rule_id for entry in control] == ["aws-access-token"], "the scanner does report the key"
        outside = sandbox_home.write(tmp_path.resolve() / "outside" / "x.env", f"KEY={self.TOKEN}\n")
        (sandbox_home.checkout / "link").symlink_to(outside.parent)
        (sandbox_home.checkout / ".gitleaksignore").write_bytes(b"\xff\xfe\x00 not text\n")
        sandbox_home.write(sandbox_home.home / "notes.txt", f"KEY={self.TOKEN}\n")
        hidden_root = sandbox_home.home / ".config" / "gh"
        sandbox_home.write(hidden_root / "x.env", f"KEY={self.TOKEN}\n")

        findings = sandbox_home.sweep(roots=[sandbox_home.checkout, hidden_root, sandbox_home.home / "nowhere"])

        assert findings == ()

    def test_a_candidate_inside_another_is_scanned_once(self, sandbox_home: _Home) -> None:
        nested = sandbox_home.workspace / "inner-checkout"
        place = sandbox_home.write(nested / "x.env", f"KEY={self.TOKEN}\n")

        findings = sandbox_home.sweep(roots=[sandbox_home.workspace, nested, sandbox_home.workspace])

        assert _located(findings) == [(str(place), "github-pat")]

    def test_a_gitleaksignore_entry_in_the_directory_form_is_itself_a_finding(self, sandbox_home: _Home) -> None:
        place = sandbox_home.write(sandbox_home.checkout / "x.env", f"KEY={self.TOKEN}\n")
        ignore = sandbox_home.write(sandbox_home.checkout / ".gitleaksignore", f"# note\n\n{place}:github-pat:1\n")

        findings = sandbox_home.sweep(roots=[sandbox_home.checkout])

        assert _located(findings) == [(str(ignore), "gitleaksignore")]
        assert findings[0].line == 3

    def test_a_gitleaksignore_entry_whose_path_holds_a_colon_is_a_finding(
        self, sandbox_home: _Home, tmp_path: Path
    ) -> None:
        """The scanner honors an entry whose path holds a colon, so the entry hides the token and is itself reported."""
        root = tmp_path.resolve() / "check:out"
        place = sandbox_home.write(root / "x.env", f"KEY={self.TOKEN}\n")
        ignore = sandbox_home.write(root / ".gitleaksignore", f"# note\n\n{place}:github-pat:1\n")

        findings = sandbox_home.sweep(roots=[root])

        assert _located(findings) == [(str(ignore), "gitleaksignore")]
        assert findings[0].line == 3

    def test_other_gitleaksignore_entries_do_not_hide_anything_and_are_not_findings(
        self, sandbox_home: _Home, tmp_path: Path
    ) -> None:
        """Seven checkouts in one sweep, each with a token and a ``.gitleaksignore`` of another form: a commit entry,
        an entry of another rule, an entry without a rule and a comment, and two commit entries (a 40 and a 64 digit
        commit id) and an entry of another rule whose paths hold a colon."""
        entries = [
            ("checkout-0", "{sha}:src/x.env:github-pat:1"),
            ("checkout-1", "{place}:aws-access-token:1"),
            ("checkout-2", "{place}"),
            ("checkout-3", "# {place}:github-pat:1"),
            ("check:out-4", "{sha}:{place}:github-pat:1"),
            ("check:out-5", "{place}:aws-access-token:1"),
            ("check:out-6", "{long_sha}:{place}:github-pat:1"),
        ]
        places = []
        for name, entry in entries:
            root = tmp_path.resolve() / name
            place = sandbox_home.write(root / "x.env", f"KEY={self.TOKEN}\n")
            line = entry.format(sha="a" * 40, long_sha="b" * 64, place=place)
            sandbox_home.write(root / ".gitleaksignore", line + "\n")
            places.append(root)

        findings = sandbox_home.sweep(roots=places)

        assert sorted(_located(findings)) == sorted((str(root / "x.env"), "github-pat") for root in places)

    def test_a_scanner_failure_fails_the_sweep_instead_of_reporting_no_finding(
        self, sandbox_home: _Home, fake_gitleaks: FakeScanner
    ) -> None:
        fake_gitleaks.configure(scan_rc=2)

        with pytest.raises(SecretScanError, match="unexpected code 2"):
            sandbox_home.sweep()

    def test_a_missing_report_fails_the_sweep(self, sandbox_home: _Home, fake_gitleaks: FakeScanner) -> None:
        fake_gitleaks.configure(report_missing=True)

        with pytest.raises(SecretScanError, match="report file is missing"):
            sandbox_home.sweep()

    def test_a_finding_that_maps_to_no_variable_fails_the_sweep(
        self, sandbox_home: _Home, fake_gitleaks: FakeScanner
    ) -> None:
        fake_gitleaks.configure(report=[_entry(line=9)], scan_rc=3)

        with pytest.raises(SecretScanError, match="outside every environment variable"):
            secret_scan._environment_findings({"ONLY": "one"})

    def test_the_scanner_is_the_pinned_one_with_the_fixed_flags_and_no_ignore_path_of_the_tree(
        self, sandbox_home: _Home, fake_gitleaks: FakeScanner
    ) -> None:
        sandbox_home.write(sandbox_home.checkout / "x.txt", "plain\n")

        sandbox_home.sweep(environment={"A": "1"})

        calls = fake_gitleaks.scan_calls
        assert [call["argv"][0] for call in calls] == ["dir", "dir", "stdin"]
        for call in calls:
            assert "--redact" in call["argv"]
            assert "--ignore-gitleaks-allow" in call["argv"]
            assert call["ignore_dir_is_empty_dir"] is True
        assert [call["argv"][-1] for call in calls[:2]] == [str(sandbox_home.checkout), str(sandbox_home.workspace)]
        assert calls[2]["stdin"] == "A=1\n"

    def test_the_hidden_locations_inside_a_directory_become_a_generated_allowlist_that_extends_the_rules(
        self, sandbox_home: _Home, fake_gitleaks: FakeScanner
    ) -> None:
        sandbox_home.write(sandbox_home.home / ".config" / "x" / "y.toml", "plain\n")
        recorded: dict[str, str] = {}
        real = secret_scan._execute

        def spy(*args: Any, **kwargs: Any) -> Any:
            rules = kwargs.get("rules_file")
            if rules is not None:
                recorded["rules"] = Path(rules).read_text(encoding="utf-8")
            return real(*args, **kwargs)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(secret_scan, "_execute", spy)
            sandbox_home.sweep(roots=[])

        text = recorded["rules"]
        assert f'path = "{secret_scan.PACKAGED_RULES_PATH}"' in text
        assert f"{re.escape(str(sandbox_home.home / '.config' / 'gh'))}" in text.replace("\\\\", "\\")
        assert "[[allowlists]]" in text


@pytest.mark.unit
class TestExclusionRulesFile(_WithoutAGitRepository):
    """The generated rules file hides exactly the listed paths, whatever characters they hold."""

    NAMES: ClassVar[tuple[str, ...]] = (
        "plain",
        "with space",
        "quote'in",
        'double"quote',
        "back\\slash",
        "brackets[1]",
        "dots.and-dash",
    )

    def test_a_hidden_path_with_special_characters_is_excluded_and_a_sibling_is_not(self, tmp_path: Path) -> None:
        """One scan of a tree holding, for each name, a hidden folder with a token and a sibling folder with a token."""
        token = fake_token(seed=22)
        root = tmp_path.resolve() / "tree"
        hidden_paths = []
        siblings = []
        for name in self.NAMES:
            hidden = root / name
            hidden.mkdir(parents=True)
            (hidden / "a.env").write_text(f"KEY={token}\n", encoding="utf-8")
            sibling = root / f"{name}-sibling"
            sibling.mkdir()
            (sibling / "b.env").write_text(f"KEY={token}\n", encoding="utf-8")
            hidden_paths.append(hidden)
            siblings.append(str(sibling / "b.env"))
        rules = secret_scan._write_exclusion_rules(
            secret_scan.PACKAGED_RULES_PATH, hidden_paths, tmp_path / "rules" / "generated.toml"
        )

        entries = secret_scan._execute(
            "dir", [str(root)], source_repo=None, input_text=None, timeout=None, expected_commits=None, rules_file=rules
        )

        assert sorted(str(entry.file) for entry in entries) == sorted(siblings)


@pytest.mark.unit
class TestBlockingEntries(_WithoutAGitRepository):
    """The report entries of a sweep that block, as findings with an absolute path and no value."""

    def test_only_a_github_rule_blocks_and_a_relative_or_missing_path_is_placed_under_the_scanned_root(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path.resolve() / "scanned"
        absolute = root / "a" / "token.env"
        entries = [
            secret_scan._Entry("github-pat", str(absolute), 3, None),
            secret_scan._Entry("github-app-token", "b/relative.env", 7, None),
            secret_scan._Entry("github-oauth", None, 1, None),
            secret_scan._Entry("aws-access-token", str(root / "other.env"), 2, None),
        ]

        findings = secret_scan._blocking(entries, root)

        assert [(finding.rule_id, finding.file, finding.line) for finding in findings] == [
            ("github-pat", str(absolute), 3),
            ("github-app-token", str(root / "b" / "relative.env"), 7),
            ("github-oauth", str(root), 1),
        ]


@pytest.mark.unit
class TestSweepTargets(_WithoutAGitRepository):
    def test_directories_are_resolved_once_each_and_the_config_directory_is_added(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        (home / ".config").mkdir(parents=True)
        work = tmp_path.resolve() / "work"
        (work / "repo").mkdir(parents=True)
        link = tmp_path.resolve() / "link-to-work"
        link.symlink_to(work)

        targets = secret_scan.sweep_targets([work, link, work / "repo"], home, [])

        expected = sorted([work, home / ".config"], key=lambda path: (len(path.parts), str(path)))
        assert targets.directories == tuple(expected)
        assert targets.files == ()

    def test_regular_dotfiles_directly_in_home_are_the_files_and_hidden_ones_are_dropped(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        home.mkdir()
        for name in (".profile", ".npmrc", ".netrc", "visible.txt"):
            (home / name).write_text("x\n", encoding="utf-8")
        (home / ".cache").mkdir()

        targets = secret_scan.sweep_targets([], home, [home / ".netrc"])

        assert targets.files == (home / ".npmrc", home / ".profile")

    def test_a_home_directory_that_does_not_exist_has_no_dotfiles(self, tmp_path: Path) -> None:
        assert secret_scan.sweep_targets([], tmp_path.resolve() / "no-home", []) == ((), ())

    def test_a_dotfile_inside_a_scanned_directory_is_not_a_separate_file_target(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        home.mkdir()
        (home / ".profile").write_text("x\n", encoding="utf-8")

        targets = secret_scan.sweep_targets([home], home, [])

        assert targets.directories == (home,)
        assert targets.files == ()


@pytest.mark.unit
class TestRunningCheckout(_WithoutAGitRepository):
    def _package(self, root: Path) -> Path:
        package = root / "src" / "devbench"
        package.mkdir(parents=True)
        return package

    def test_the_project_root_variable_names_the_checkout(self, tmp_path: Path) -> None:
        root = tmp_path / "elsewhere"
        root.mkdir()

        found = secret_scan.running_checkout({"DEVBENCH_PROJECT_ROOT": str(root)}, tmp_path / "ignored")

        assert found == root

    def test_a_project_root_that_is_not_a_directory_is_an_error_naming_the_variable(self, tmp_path: Path) -> None:
        with pytest.raises(SecretScanError, match="DEVBENCH_PROJECT_ROOT"):
            secret_scan.running_checkout({"DEVBENCH_PROJECT_ROOT": str(tmp_path / "missing")}, tmp_path)

    def test_without_the_variable_the_directory_holding_the_devbench_pyproject_is_found(self, tmp_path: Path) -> None:
        root = tmp_path.resolve() / "checkout"
        package = self._package(root)
        (root / "pyproject.toml").write_text('[project]\nname = "devbench"\n', encoding="utf-8")

        assert secret_scan.running_checkout({}, package) == root

    def test_an_empty_project_root_variable_means_unset(self, tmp_path: Path) -> None:
        root = tmp_path.resolve() / "checkout"
        package = self._package(root)
        (root / "pyproject.toml").write_text('[project]\nname = "devbench"\n', encoding="utf-8")

        assert secret_scan.running_checkout({"DEVBENCH_PROJECT_ROOT": ""}, package) == root

    @pytest.mark.parametrize(
        "pyproject",
        [None, '[project]\nname = "another"\n', "not = [valid", "[tool.x]\nname = 1\n", "project = 3\n"],
    )
    def test_a_wheel_layout_or_another_project_gives_no_checkout(self, tmp_path: Path, pyproject: str | None) -> None:
        root = tmp_path.resolve() / "site"
        package = self._package(root)
        if pyproject is not None:
            (root / "pyproject.toml").write_text(pyproject, encoding="utf-8")

        assert secret_scan.running_checkout({}, package) is None

    def test_the_real_package_resolves_to_this_checkout(self) -> None:
        package = Path(secret_scan.__file__).resolve().parent

        assert secret_scan.running_checkout({}, package) == package.parent.parent


@pytest.mark.unit
class TestSweepMessages(_WithoutAGitRepository):
    def test_each_finding_is_the_fr_16_message_with_its_place_and_rule(self) -> None:
        findings = [
            Finding("github-pat", "/home/u/.npmrc", 3, None, secret_scan.SOURCE_AGENT_SWEEP),
            Finding("github-oauth", "ENV:SOME_KEY", 7, None, secret_scan.SOURCE_AGENT_SWEEP),
        ]

        assert secret_scan.sweep_messages(findings) == [
            "GitHub credential readable by agent sessions: /home/u/.npmrc (github-pat). "
            "Move it to GH_TOKEN_FILE or another hidden location (docs/git-ops-modes.md#who-can-push).",
            "GitHub credential readable by agent sessions: ENV:SOME_KEY (github-oauth). "
            "Move it to GH_TOKEN_FILE or another hidden location (docs/git-ops-modes.md#who-can-push).",
        ]

    def test_an_ignore_entry_is_reported_with_its_own_text(self) -> None:
        finding = Finding("gitleaksignore", "/work/repo/.gitleaksignore", 2, None, secret_scan.SOURCE_AGENT_SWEEP)

        assert secret_scan.sweep_messages([finding]) == [
            "a .gitleaksignore entry hides a GitHub credential finding from the sweep: /work/repo/.gitleaksignore. "
            "Remove the entry, or move the credential to GH_TOKEN_FILE or another hidden location "
            "(docs/git-ops-modes.md#who-can-push)."
        ]

    def test_more_findings_than_the_limit_are_counted_not_listed_and_all_are_logged(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        findings = [Finding("github-pat", f"/p/{index}", 1, None, secret_scan.SOURCE_AGENT_SWEEP) for index in range(5)]

        with caplog.at_level("ERROR", logger="devbench.secret_scan"):
            messages = secret_scan.sweep_messages(findings, limit=2)

        assert len(messages) == 3
        assert messages[2] == "and 3 more GitHub credential findings readable by agent sessions."
        assert caplog.messages == [f"[AGENT_CREDENTIAL_FOUND] /p/{index} rule=github-pat" for index in range(5)]

    def test_nothing_found_gives_no_message_and_no_log(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level("DEBUG", logger="devbench.secret_scan"):
            assert secret_scan.sweep_messages([]) == []

        assert caplog.messages == []
