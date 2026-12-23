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
from typing import Any

import pytest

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

    @pytest.mark.parametrize(
        "content",
        [
            'title = "ours"\n',
            "[extend]\nuseDefault = false\n",
            '[extend]\npath = "other.toml"\n',
            "useDefault = true\n",
            '[extend]\nuseDefault = "true"\n',
        ],
        ids=["no-extend", "use-default-false", "extend-without-use-default", "top-level-use-default", "string-value"],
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
