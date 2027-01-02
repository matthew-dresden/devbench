"""Fail-closed secret scanning: the only code in devbench that runs gitleaks (spec 2 FR-8, FR-9).

devbench scans exactly the content it is about to upload and refuses on any doubt. This module
owns the scanner: it verifies the binary against the single pin (``GITLEAKS_VERSION``), runs every
scan with the same fixed flags, reduces each report entry to rule, file, line and commit, and
raises a specific exception for every failure mode. Nothing here ever returns scanner output: the
standard output and standard error of a scan are discarded after the commit count is read, so a
secret cannot reach a log, a comment, a file or an exception message.

Three outcomes, three exception types:

* :class:`SecretScanUnavailable` -- the scanner or its rules cannot be used at all (absent, another
  version, unusable operator rules). ``devbench check`` and ``devbench start`` report these.
* :class:`SecretScanError` -- a scan ran but its result cannot be trusted (unexpected exit code,
  unreadable report, a commit count that does not match, a timeout). gitleaks fails open on an
  unknown revision, so the commit count is checked here rather than assumed.
* :class:`SecretFindings` -- the scan completed and found secrets. Raised by the callers that own
  a push or a commit, never by the runner itself.

None of them subclasses ``RuntimeError``, so no existing ``except RuntimeError`` can swallow a scan
problem.
"""

from __future__ import annotations

import bisect
import functools
import json
import logging
import os
import re
import shutil
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from devbench.config import WORKSPACE_ROOT
from devbench.constants import (
    AGENT_CREDENTIAL_FOUND_LOG_FORMAT,
    AGENT_CREDENTIAL_FOUND_TEMPLATE,
    AGENT_GITLEAKSIGNORE_HIDES_TEMPLATE,
    AGENT_SWEEP_BLOCKING_RULE_PREFIX,
    AGENT_SWEEP_CONFIG_DIR_NAME,
    AGENT_SWEEP_ENV_LABEL_TEMPLATE,
    AGENT_SWEEP_GITLEAKSIGNORE_RULE,
    AGENT_SWEEP_MORE_TEMPLATE,
    AGENT_SWEEP_RULES_FILE_NAME,
    DEVBENCH_PROJECT_NAME,
    GITLEAKS_FINDINGS_EXIT_CODE,
    GITLEAKS_VERSION,
    GITLEAKS_VERSION_TIMEOUT_SECONDS,
    GITLEAKSIGNORE_FILE_NAME,
    MIN_GIT_VERSION,
    OPERATOR_GITLEAKS_RULES_SUBPATH,
    PROJECT_ROOT_ENV_VAR,
    RAW_RESPONSE_PREVIEW_CHARS,
    SECRET_FINDINGS_DISPLAY_LIMIT,
    SECRET_SCAN_TIMEOUT_SECONDS,
    SUBPROCESS_ERROR_EXIT_CODE,
)
from devbench.utils.process import run_command

_log = logging.getLogger(__name__)

SOURCE_STAGED = "staged"
SOURCE_PUSH_RANGE = "push-range"
SOURCE_COMMIT_MESSAGE = "commit-message"
SOURCE_PR_TEXT = "pr-text"
SOURCE_AGENT_SWEEP = "agent-sweep"

#: The rules devbench ships: the pinned version's built-in rules and nothing else.
PACKAGED_RULES_PATH: Path = Path(__file__).resolve().parent / "gitleaks" / "devbench-gitleaks.toml"

_INSTALL_DOC = "docs/zero-to-ready.md"
_COMMIT_COUNT_RE = re.compile(r"\bINF (\d+) commits? scanned\.")
_GIT_VERSION_RE = re.compile(r"git version (\d+(?:\.\d+)*)")
#: A full object id (SHA-1, or SHA-256 repositories). The single definition: the scanner interpolates a
#: value matching it into one ``--log-opts`` argument, and the push gate validates git output with it.
#: ``\Z`` rather than ``$`` so a trailing newline never passes.
OBJECT_ID_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_MESSAGE_MARKER = "=== devbench commit {index} ==="


# The public names SecretScanProblem and SecretFindings are fixed by the spec and imported by later
# tasks. The classes carry the Error suffix pep8-naming (N818) requires of an Exception subclass, and
# the spec's names are bound to them directly below each definition.
class SecretScanProblemError(Exception):
    """Base of the two ways a scan cannot be trusted: unavailable and error."""


SecretScanProblem = SecretScanProblemError


class SecretScanUnavailable(SecretScanProblem):
    """The scanner or its rules cannot be used (absent, wrong version, unusable operator rules)."""


class SecretScanError(SecretScanProblem):
    """A scan ran but its result cannot be trusted. The message never carries scanner output."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"secret scan failed: {reason}")


@dataclass(frozen=True)
class Finding:
    """One finding reduced to what may be shown: rule, file, line, commit and where it was found.

    ``file`` is ``None`` for a finding in text (a commit message, a pull request title and body);
    ``commit`` is ``None`` for a finding that is not in a commit (staged content, pull request text).
    """

    rule_id: str
    file: str | None
    line: int
    commit: str | None
    source: str


class SecretFindingsError(Exception):
    """A completed scan found secrets. Carries only :class:`Finding` records, never a value."""

    def __init__(self, findings: Sequence[Finding], source: str) -> None:
        self.findings: tuple[Finding, ...] = tuple(findings)
        self.source = source
        super().__init__(f"secret scan found {len(self.findings)} finding(s) in {source}")


SecretFindings = SecretFindingsError


class _Entry(NamedTuple):
    """A validated report entry before it is given a source."""

    rule_id: str
    file: str | None
    line: int
    commit: str | None


def _unavailable_message(detail: str, remedy: str) -> str:
    return (
        f"secret scanner: gitleaks {GITLEAKS_VERSION} is required before devbench can push; "
        f"{detail}. {remedy}; see {_INSTALL_DOC}."
    )


def _install_remedy() -> str:
    return "Install it with 'make install-gitleaks' in the devbench checkout"


@functools.cache
def verify_scanner() -> Path:
    """Return the path of the gitleaks binary on ``PATH`` after checking it is the pinned version.

    The binary is found with ``shutil.which("gitleaks")``; no setting selects another one. A leading
    ``v`` in ``gitleaks version`` is tolerated. The verified path is cached for the process; a failed
    verification is never cached.

    Raises:
        SecretScanUnavailable: the binary is absent, exits non-zero, does not finish, or prints any
            other version.
    """
    found = shutil.which("gitleaks")
    if found is None:
        raise SecretScanUnavailable(_unavailable_message("not found on PATH", _install_remedy()))
    rc, stdout, _ = run_command([found, "version"], timeout=GITLEAKS_VERSION_TIMEOUT_SECONDS)
    if rc == SUBPROCESS_ERROR_EXIT_CODE:
        detail = "'gitleaks version' did not finish (it could not start or timed out)"
        raise SecretScanUnavailable(_unavailable_message(detail, _install_remedy()))
    if rc != 0:
        detail = f"'gitleaks version' exited with code {rc}"
        raise SecretScanUnavailable(_unavailable_message(detail, _install_remedy()))
    lines = stdout.strip().splitlines()
    reported = lines[0].strip()[:RAW_RESPONSE_PREVIEW_CHARS] if lines else ""
    if reported.removeprefix("v") != GITLEAKS_VERSION:
        detail = f"found {reported or 'no version output'}"
        raise SecretScanUnavailable(_unavailable_message(detail, _install_remedy()))
    return Path(found)


def _resolve_rules() -> Path:
    """Return the rules file: the operator's when present and valid, else the packaged one.

    A zero-byte operator file counts as no file: on Linux the sandbox that keeps agents from writing that path binds an
    empty placeholder over it while a session runs. A file that holds only blank lines or comments is refused like any
    file without ``[extend] useDefault = true``.
    """
    operator = WORKSPACE_ROOT / OPERATOR_GITLEAKS_RULES_SUBPATH
    if operator.is_file() and operator.stat().st_size > 0:
        _require_default_rules(operator)
        return operator
    if not PACKAGED_RULES_PATH.is_file():
        detail = f"the packaged rules {PACKAGED_RULES_PATH} are missing"
        raise SecretScanUnavailable(_unavailable_message(detail, "Reinstall devbench"))
    return PACKAGED_RULES_PATH


def _require_default_rules(path: Path) -> None:
    """Refuse an operator rules file that does not extend the pinned version's built-in rules."""
    remedy = "Add '[extend]' with 'useDefault = true' to the file, or remove it to use the packaged rules"
    try:
        parsed = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise SecretScanUnavailable(
            _unavailable_message(f"cannot read the operator rules {path}: {exc}", remedy)
        ) from exc
    except tomllib.TOMLDecodeError as exc:
        raise SecretScanUnavailable(
            _unavailable_message(f"the operator rules {path} are not valid TOML", remedy)
        ) from exc
    extend = parsed.get("extend")
    if not (isinstance(extend, dict) and extend.get("useDefault") is True):
        detail = (
            f"the operator rules {path} must contain '[extend] useDefault = true' so the built-in rules stay in force"
        )
        raise SecretScanUnavailable(_unavailable_message(detail, remedy))


def _fixed_flags(rules: Path, ignore_dir: Path, report: Path, timeout: int) -> list[str]:
    """The flags on every scan. They make the target repo's own gitleaks files and comments inert."""
    return [
        "--no-banner",
        "--no-color",
        "--log-level",
        "info",
        "--config",
        str(rules),
        "-i",
        str(ignore_dir),
        "--ignore-gitleaks-allow",
        "--redact",
        "--exit-code",
        str(GITLEAKS_FINDINGS_EXIT_CODE),
        "--report-format",
        "json",
        "--report-path",
        str(report),
        "--timeout",
        str(timeout),
    ]


def _neutral_source(repo_path: Path, scratch: Path) -> Path:
    """Return a directory that exposes only the git history of *repo_path*, never its working-tree files.

    gitleaks reads ``<source>/.gitleaksignore`` whatever ``-i`` says, so scanning the repository path
    itself would let the repository silence its own findings. The returned directory holds a single
    ``.git`` file that points at the repository's git directory: ``git log`` and ``git diff --cached``
    work through it, and there is no ignore file or rules file for the repository to plant.

    Raises:
        SecretScanError: The repository's git directory cannot be located.
    """
    rc, git_dir, _ = run_command(
        ["git", "rev-parse", "--absolute-git-dir"], cwd=repo_path, timeout=GITLEAKS_VERSION_TIMEOUT_SECONDS
    )
    resolved = git_dir.strip()
    if rc != 0 or not resolved:
        raise SecretScanError("the repository's git directory cannot be found")
    view = scratch / "source"
    view.mkdir()
    (view / ".git").write_text(f"gitdir: {resolved}\n", encoding="utf-8")
    return view


def _scanner_environment() -> dict[str, str]:
    """The process environment without any ``GITLEAKS_*`` setting, which could change rules or baselines."""
    return {name: value for name, value in os.environ.items() if not name.startswith("GITLEAKS_")}


def _execute(
    subcommand: str,
    extra_args: Sequence[str],
    *,
    source_repo: Path | None,
    input_text: str | None,
    timeout: int | None,
    expected_commits: int | None,
    rules_file: Path | None = None,
) -> list[_Entry]:
    """Run one gitleaks scan and return its validated report entries.

    The scan runs with an empty directory as its ignore path, a private report file and, for a
    repository scan, a neutral view of *source_repo* (see :func:`_neutral_source`), all removed
    afterwards. No ``GITLEAKS_*`` environment variable reaches the scanner. Standard output and
    standard error are used only to read the commit count. The rules in force are used unless
    *rules_file* names another file (the credential sweep passes one that extends them).
    """
    scanner = verify_scanner()
    rules = _resolve_rules() if rules_file is None else rules_file
    effective_timeout = SECRET_SCAN_TIMEOUT_SECONDS if timeout is None else timeout
    with tempfile.TemporaryDirectory(prefix="devbench-gitleaks-") as scratch_name:
        scratch = Path(scratch_name)
        ignore_dir = scratch / "empty"
        ignore_dir.mkdir()
        report = scratch / "report.json"
        source_args = [str(_neutral_source(source_repo, scratch))] if source_repo is not None else []
        argv = [
            str(scanner),
            subcommand,
            *_fixed_flags(rules, ignore_dir, report, effective_timeout),
            *extra_args,
            *source_args,
        ]
        rc, _stdout, stderr = run_command(
            argv, timeout=effective_timeout, env=_scanner_environment(), input_text=input_text
        )
        entries = _read_report(report, rc)
    if expected_commits is not None:
        _require_commit_count(stderr, expected_commits)
    return entries


def _read_report(report: Path, rc: int) -> list[_Entry]:
    """Validate the exit code against the report and reduce the report to :class:`_Entry` records."""
    if rc == SUBPROCESS_ERROR_EXIT_CODE:
        raise SecretScanError("gitleaks timed out or could not start")
    if rc not in (0, GITLEAKS_FINDINGS_EXIT_CODE):
        raise SecretScanError(f"gitleaks exited with unexpected code {rc}")
    try:
        data = json.loads(report.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SecretScanError("the gitleaks report file is missing") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise SecretScanError("the gitleaks report file cannot be read") from exc
    except json.JSONDecodeError as exc:
        raise SecretScanError("the gitleaks report is not valid JSON") from exc
    if not isinstance(data, list):
        raise SecretScanError("the gitleaks report is not a JSON list")
    if rc == 0 and data:
        raise SecretScanError("gitleaks reported exit 0 with a non-empty report")
    if rc == GITLEAKS_FINDINGS_EXIT_CODE and not data:
        raise SecretScanError("gitleaks reported exit 3 with an empty report")
    return [_reduce_entry(raw) for raw in data]


def _reduce_entry(raw: object) -> _Entry:
    """Keep rule, file, line and commit of one report entry and drop everything else."""
    if not isinstance(raw, dict):
        raise SecretScanError("a gitleaks report entry is malformed")
    rule_id = raw.get("RuleID")
    line = raw.get("StartLine")
    file = raw.get("File")
    commit = raw.get("Commit")
    if not isinstance(rule_id, str) or not rule_id or isinstance(line, bool) or not isinstance(line, int):
        raise SecretScanError("a gitleaks report entry is malformed")
    if not (file is None or isinstance(file, str)) or not (commit is None or isinstance(commit, str)):
        raise SecretScanError("a gitleaks report entry is malformed")
    return _Entry(rule_id=rule_id, file=file or None, line=line, commit=commit or None)


def _require_commit_count(stderr: str, expected: int) -> None:
    """Require exactly one ``INF <n> commits scanned.`` line that equals ``expected``.

    gitleaks exits 0 with "0 commits scanned" when a revision in ``--log-opts`` does not resolve, so
    a clean exit alone proves nothing about what was read.
    """
    counts = _COMMIT_COUNT_RE.findall(stderr)
    if not counts:
        raise SecretScanError("gitleaks reported no commit-count line")
    if len(counts) > 1:
        raise SecretScanError("gitleaks reported more than one commit-count line")
    scanned = int(counts[0])
    if scanned != expected:
        raise SecretScanError(f"gitleaks scanned {scanned} commit(s) but {expected} were expected")


def _require_revision(value: str, role: str) -> None:
    """Refuse anything but a full commit id: the value is placed inside one ``--log-opts`` argument."""
    if not OBJECT_ID_RE.match(value):
        raise SecretScanError(f"the {role} is not a full commit id")


def scan_range(
    repo_path: Path,
    src: str,
    boundary: Sequence[str],
    *,
    expected_commits: int,
    timeout: int | None = None,
) -> tuple[Finding, ...]:
    """Scan the commits reachable from ``src`` but not from any ``boundary`` commit.

    ``src`` and every ``boundary`` entry must be full commit ids. ``expected_commits`` is how many
    commits that range holds; the scan is refused unless gitleaks reports exactly that many.

    Raises:
        SecretScanUnavailable: the scanner or its rules are unusable.
        SecretScanError: the result cannot be trusted, including a commit-count mismatch.
    """
    _require_revision(src, "push source")
    for revision in boundary:
        _require_revision(revision, "range boundary")
    log_opts = src if not boundary else f"{src} --not {' '.join(boundary)}"
    entries = _execute(
        "git",
        [f"--log-opts={log_opts}"],
        source_repo=repo_path,
        input_text=None,
        timeout=timeout,
        expected_commits=expected_commits,
    )
    return tuple(Finding(e.rule_id, e.file, e.line, e.commit, SOURCE_PUSH_RANGE) for e in entries)


def scan_staged(repo_path: Path, *, timeout: int | None = None) -> tuple[Finding, ...]:
    """Scan the staged changes of ``repo_path`` before any commit exists."""
    entries = _execute(
        "git",
        ["--pre-commit", "--staged"],
        source_repo=repo_path,
        input_text=None,
        timeout=timeout,
        expected_commits=None,
    )
    return tuple(Finding(e.rule_id, e.file, e.line, None, SOURCE_STAGED) for e in entries)


def scan_text(text: str, *, source: str, timeout: int | None = None) -> tuple[Finding, ...]:
    """Scan free text, for example a pull request title and body, on standard input."""
    entries = _execute("stdin", [], source_repo=None, input_text=text, timeout=timeout, expected_commits=None)
    return tuple(Finding(e.rule_id, None, e.line, None, source) for e in entries)


def scan_commit_messages(commits: Sequence[tuple[str, str]], *, timeout: int | None = None) -> tuple[Finding, ...]:
    """Scan ``(commit id, message)`` pairs in one run and attribute each finding to its commit.

    The messages are joined with one marker line per commit, so a finding's line number says which
    commit's message holds it.
    """
    if not commits:
        return ()
    lines: list[str] = []
    first_lines: list[int] = []
    for index, (_, message) in enumerate(commits):
        first_lines.append(len(lines) + 1)
        lines.append(_MESSAGE_MARKER.format(index=index))
        lines.extend(message.splitlines() or [""])
    entries = _execute(
        "stdin", [], source_repo=None, input_text="\n".join(lines) + "\n", timeout=timeout, expected_commits=None
    )
    findings: list[Finding] = []
    for entry in entries:
        position = bisect.bisect_right(first_lines, entry.line) - 1
        if position < 0:
            raise SecretScanError("a finding lies outside every commit message")
        findings.append(Finding(entry.rule_id, None, entry.line, commits[position][0], SOURCE_COMMIT_MESSAGE))
    return tuple(findings)


def format_findings(findings: Sequence[Finding], limit: int = SECRET_FINDINGS_DISPLAY_LIMIT) -> str:
    """Render findings as ``<rule> <file>:<line>[ @<commit7>]`` entries, at most ``limit`` of them."""
    shown = []
    for finding in findings[:limit]:
        place = f"{finding.file}:{finding.line}" if finding.file else f"line {finding.line}"
        suffix = f" @{finding.commit[:7]}" if finding.commit else ""
        shown.append(f"{finding.rule_id} {place}{suffix}")
    remainder = len(findings) - limit
    if remainder > 0:
        shown.append(f"and {remainder} more")
    return "; ".join(shown)


def _git_version_error() -> str | None:
    """Return an error message when git is older than ``MIN_GIT_VERSION`` or unreadable, else ``None``."""
    required = ".".join(str(part) for part in MIN_GIT_VERSION)
    remedy = f"upgrade git; see {_INSTALL_DOC}."
    rc, stdout, _ = run_command(["git", "--version"], timeout=GITLEAKS_VERSION_TIMEOUT_SECONDS)
    match = _GIT_VERSION_RE.match(stdout.strip()) if rc == 0 else None
    if match is None:
        return (
            f"git {required} or later is required (found an unknown version: could not read 'git --version'); {remedy}"
        )
    found = match.group(1)
    parts = tuple(int(part) for part in found.split("."))
    if (parts + (0, 0))[:2] < MIN_GIT_VERSION:
        return f"git {required} or later is required (found {found}); {remedy}"
    return None


def preflight_errors() -> list[str]:
    """Return one message per unmet requirement of devbench's push scan; empty when all are met.

    Checks the scanner at the pin, the rules in force, and git at ``MIN_GIT_VERSION`` or later.
    ``devbench check`` and ``devbench start`` print these and exit 1; both skip the call under
    ``git_ops.local_only`` because no push exists there.
    """
    errors: list[str] = []
    for check in (verify_scanner, _resolve_rules):
        try:
            check()
        except SecretScanUnavailable as exc:
            errors.append(str(exc))
    git_error = _git_version_error()
    if git_error is not None:
        errors.append(git_error)
    return errors


# ---------------------------------------------------------------------------
# The credential sweep: a GitHub token an agent session could read (spec 2 FR-16)
# ---------------------------------------------------------------------------


def _is_inside(path: Path, parent: Path) -> bool:
    """Return whether *path* equals *parent* or lies below it. Both must already be resolved."""
    return path == parent or parent in path.parents


def running_checkout(variables: Mapping[str, str], package_dir: Path) -> Path | None:
    """Return the devbench checkout this process runs from, or ``None`` for an installed wheel.

    ``DEVBENCH_PROJECT_ROOT`` in *variables* names it when set. Otherwise it is the nearest directory above
    *package_dir* (the imported ``devbench`` package) that holds a ``pyproject.toml`` whose project is named
    ``devbench``.

    Raises:
        SecretScanError: ``DEVBENCH_PROJECT_ROOT`` is set but is not a directory, so a typo cannot skip the scan.
    """
    configured = variables.get(PROJECT_ROOT_ENV_VAR, "")
    if configured:
        root = Path(configured)
        if not root.is_dir():
            raise SecretScanError(f"{PROJECT_ROOT_ENV_VAR} is set to '{configured}', which is not a directory")
        return root
    for parent in package_dir.resolve().parents:
        try:
            project = tomllib.loads((parent / "pyproject.toml").read_text(encoding="utf-8")).get("project", {})
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            continue
        if isinstance(project, dict) and project.get("name") == DEVBENCH_PROJECT_NAME:
            return parent
    return None


class SweepTargets(NamedTuple):
    """What the credential sweep scans: directories with ``gitleaks dir`` and single files one by one."""

    directories: tuple[Path, ...]
    files: tuple[Path, ...]


def sweep_targets(roots: Sequence[Path], home: Path, hidden: Sequence[Path]) -> SweepTargets:
    """Choose what an agent session can read that the sweep scans.

    The directories are the existing *roots* and ``~/.config``, resolved, each scanned once (a directory inside another
    is covered by it). The files are the regular files directly in *home* whose names start with a dot, by the file a
    link points at. Anything equal to or inside a *hidden* location is dropped: agents cannot read it.
    """
    hidden_resolved = [path.resolve(strict=False) for path in hidden]

    def readable(path: Path) -> bool:
        return not any(_is_inside(path, location) for location in hidden_resolved)

    wanted = {path.resolve(strict=False) for path in [*roots, home / AGENT_SWEEP_CONFIG_DIR_NAME]}
    directories: list[Path] = []
    for candidate in sorted(wanted, key=lambda path: (len(path.parts), str(path))):
        if candidate.is_dir() and readable(candidate) and not any(_is_inside(candidate, kept) for kept in directories):
            directories.append(candidate)
    files: dict[Path, None] = {}
    for entry in sorted(home.iterdir()) if home.is_dir() else []:
        target = entry.resolve(strict=False)
        covered = any(_is_inside(target, kept) for kept in directories)
        if entry.name.startswith(".") and target.is_file() and readable(target) and not covered:
            files.setdefault(target, None)
    return SweepTargets(tuple(directories), tuple(files))


def _write_exclusion_rules(base_rules: Path, excluded: Sequence[Path], destination: Path) -> Path:
    """Write a rules file that extends *base_rules* and ignores every path equal to or below *excluded*.

    The values are JSON strings, which are valid TOML basic strings, so no path can end the string early.
    """
    patterns = [json.dumps(f"^{re.escape(str(path))}(/|$)") for path in excluded]
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        f"[extend]\npath = {json.dumps(str(base_rules))}\n\n"
        f'[[allowlists]]\ndescription = "locations hidden from agent sessions"\npaths = [{", ".join(patterns)}]\n',
        encoding="utf-8",
    )
    return destination


def _hides_a_github_finding(candidate: Path) -> int | None:
    """Return the line of the first ``.gitleaksignore`` entry of *candidate* that hides a GitHub finding, or ``None``.

    gitleaks reads ``<source>/.gitleaksignore`` for a directory scan whatever ``-i`` says, so a scanned tree can silence
    its own token. An entry of the directory form (``path:rule:line``) whose rule starts with ``github-`` does that;
    the commit form (``commit:path:rule:line``, which starts with a commit id) and other rules cannot hide a GitHub
    finding of a directory scan. The path may hold a colon, so the rule is the second field from the end.
    """
    ignore_file = candidate / GITLEAKSIGNORE_FILE_NAME
    if not ignore_file.is_file():
        return None
    with ignore_file.open(encoding="utf-8", errors="replace") as handle:
        for number, line in enumerate(handle, start=1):
            fields = line.strip().split(":")
            if line.lstrip().startswith("#") or len(fields) < 3:
                continue
            if len(fields) >= 4 and OBJECT_ID_RE.match(fields[0]):
                continue
            if fields[-2].startswith(AGENT_SWEEP_BLOCKING_RULE_PREFIX):
                return number
    return None


def _blocking(entries: Sequence[_Entry], root: Path) -> list[Finding]:
    """Keep the entries of a rule whose id starts with ``github-`` as findings with an absolute path."""
    findings: list[Finding] = []
    for entry in entries:
        if entry.rule_id.startswith(AGENT_SWEEP_BLOCKING_RULE_PREFIX):
            located = Path(entry.file) if entry.file else root
            where = located if located.is_absolute() else root / located
            findings.append(Finding(entry.rule_id, str(where), entry.line, None, SOURCE_AGENT_SWEEP))
    return findings


def _environment_findings(environment: Mapping[str, str]) -> list[Finding]:
    """Scan the environment, one ``NAME=value`` line per variable in name order, and name each variable found.

    A newline inside a value is replaced by a space so one variable stays one line and a finding maps back to its name.
    """
    names = sorted(environment)
    text = "".join(f"{name}={environment[name].replace(chr(10), ' ')}\n" for name in names)
    findings: list[Finding] = []
    for entry in _execute("stdin", [], source_repo=None, input_text=text, timeout=None, expected_commits=None):
        if not entry.rule_id.startswith(AGENT_SWEEP_BLOCKING_RULE_PREFIX):
            continue
        if not 1 <= entry.line <= len(names):
            raise SecretScanError("a finding lies outside every environment variable")
        label = AGENT_SWEEP_ENV_LABEL_TEMPLATE.format(name=names[entry.line - 1])
        findings.append(Finding(entry.rule_id, label, entry.line, None, SOURCE_AGENT_SWEEP))
    return findings


def sweep_agent_readable(
    *, roots: Sequence[Path], home: Path, hidden: Sequence[Path], environment: Mapping[str, str]
) -> tuple[Finding, ...]:
    """Return every GitHub credential finding in what an agent session can read.

    Scans each directory of :func:`sweep_targets` with ``gitleaks dir``, each home dotfile with
    ``gitleaks dir <file>`` and *environment* with ``gitleaks stdin``, all with the pinned scanner and the rules in
    force. A directory scan skips the *hidden* locations inside it through a generated rules file; nothing the
    scanned tree holds can add an exclusion. Only a rule id that starts with ``github-`` is returned, and a
    ``.gitleaksignore`` entry that hides such a finding is returned as a finding of rule ``gitleaksignore``. A
    finding carries a path or ``ENV:NAME``, a rule and a line, never the value.

    Raises:
        SecretScanUnavailable: the scanner or its rules cannot be used.
        SecretScanError: a scan ran but its result cannot be trusted.
    """
    base_rules = _resolve_rules()
    targets = sweep_targets(roots, home, hidden)
    hidden_resolved = [path.resolve(strict=False) for path in hidden]
    findings: list[Finding] = []
    with tempfile.TemporaryDirectory(prefix="devbench-sweep-") as scratch_name:
        scratch = Path(scratch_name)
        for index, candidate in enumerate(targets.directories):
            excluded = [path for path in hidden_resolved if path != candidate and candidate in path.parents]
            rules = (
                _write_exclusion_rules(base_rules, excluded, scratch / str(index) / AGENT_SWEEP_RULES_FILE_NAME)
                if excluded
                else None
            )
            entries = _execute(
                "dir",
                [str(candidate)],
                source_repo=None,
                input_text=None,
                timeout=None,
                expected_commits=None,
                rules_file=rules,
            )
            findings.extend(_blocking(entries, candidate))
            hiding_line = _hides_a_github_finding(candidate)
            if hiding_line is not None:
                ignore_path = str(candidate / GITLEAKSIGNORE_FILE_NAME)
                findings.append(
                    Finding(AGENT_SWEEP_GITLEAKSIGNORE_RULE, ignore_path, hiding_line, None, SOURCE_AGENT_SWEEP)
                )
        for file in targets.files:
            entries = _execute(
                "dir", [str(file)], source_repo=None, input_text=None, timeout=None, expected_commits=None
            )
            findings.extend(_blocking(entries, file.parent))
    findings.extend(_environment_findings(environment))
    return tuple(findings)


def sweep_messages(findings: Sequence[Finding], limit: int = SECRET_FINDINGS_DISPLAY_LIMIT) -> list[str]:
    """Return one message per finding, at most *limit* of them and then a count of the rest, and log every finding.

    The log line carries the path or ``ENV:NAME`` and the rule, never a value (a :class:`Finding` holds none).
    """
    messages: list[str] = []
    for finding in findings:
        _log.error(AGENT_CREDENTIAL_FOUND_LOG_FORMAT, finding.file, finding.rule_id)
    for finding in findings[:limit]:
        if finding.rule_id == AGENT_SWEEP_GITLEAKSIGNORE_RULE:
            messages.append(AGENT_GITLEAKSIGNORE_HIDES_TEMPLATE.format(path=finding.file))
        else:
            messages.append(AGENT_CREDENTIAL_FOUND_TEMPLATE.format(where=finding.file, rule=finding.rule_id))
    remainder = len(findings) - limit
    if remainder > 0:
        messages.append(AGENT_SWEEP_MORE_TEMPLATE.format(count=remainder))
    return messages
