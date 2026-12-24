"""Shared fixtures for the secret-scan integration tests (spec 2, Section 10.2).

* ``bare_origin``: a local bare repository as ``origin``, a clone of it and a pushed baseline.
* ``seed_workspace``: a minimal devbench workspace around that clone, for subprocess runs of
  ``devbench git-ops`` and ``devbench git-ops-finalize`` (rule 2).
* ``pinned_scanner``: the real gitleaks at the pin. It fails, never skips, when the binary is absent
  or another version, so a missing scanner cannot turn the suite green (rule 9).
* ``fake_token`` and ``assert_secret_absent``: tokens built at runtime from a seeded generator so no
  token-shaped literal is committed (rule 8), and the one place that proves a secret value did not
  reach a log, an audit comment, stdout, stderr or a findings file (rule 10, AC-41).

Credentials are always a dummy: ``GH_TOKEN`` is a placeholder and ``DEVBENCH_GH_TOKEN_FILE`` points
at an absent path (rule 1), and the remote is a local path, which ignores credentials.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import string
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest
from git_identity import ensure_identity

from devbench import secret_scan
from devbench.constants import GITLEAKS_VERSION

TOKEN_ALPHABET = string.ascii_letters + string.digits

#: The keys a findings file may hold (spec Section 5.7). Never the secret, the match, the message,
#: the author, the email, the fingerprint or the entropy.
FINDINGS_FILE_KEYS = frozenset({"unit_id", "attempt", "max_attempts", "source", "history_rewrite_required", "findings"})
FINDING_KEYS = frozenset({"rule_id", "file", "line", "commit"})

UNIT_ID = "EX-F1-S1-T1"
REPO = "org/repo-a"
SINGLE_BRANCH = "feat/combined"


def fake_token(seed: int = 7) -> str:
    """A GitHub-token-shaped string built at runtime from a seeded generator; never a real credential."""
    rng = random.Random(seed)
    return "ghp_" + "".join(rng.choice(TOKEN_ALPHABET) for _ in range(36))


def git(cwd: Path, *args: str) -> str:
    """Run git in ``cwd`` and return its stripped standard output."""
    result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return result.stdout.strip()


def commit_file(repo: Path, relpath: str, content: str, message: str) -> str:
    """Write ``content`` to ``relpath``, commit it with ``message`` and return the new commit id."""
    path = repo / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    git(repo, "add", relpath)
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def remote_refs(bare: Path) -> dict[str, str]:
    """The refs a bare repository advertises, read with ``git ls-remote`` (never remote-tracking refs)."""
    listing = subprocess.run(["git", "ls-remote", str(bare)], capture_output=True, text=True, check=True).stdout
    return {ref: sha for sha, ref in (line.split("\t") for line in listing.splitlines())}


@dataclass(frozen=True)
class BareOrigin:
    """A bare ``origin``, a clone of it and the baseline commit both hold on ``main``."""

    bare: Path
    clone: Path
    base: str


def empty_origin_clone(
    tmp_path: Path, *, origin_name: str = "origin.git", clone_name: str = "clone"
) -> tuple[Path, Path]:
    """An empty bare ``origin`` and a clone of it on ``main``: nothing committed, nothing pushed.

    The clone lets git choose the identity (the shared helper) and signs nothing, so a host's signing
    setup never blocks a commit.
    """
    bare = tmp_path / origin_name
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    clone = tmp_path / clone_name
    subprocess.run(["git", "clone", "-q", str(bare), str(clone)], check=True, capture_output=True)
    ensure_identity(clone)
    git(clone, "config", "commit.gpgsign", "false")
    git(clone, "checkout", "-q", "-b", "main")
    return bare, clone


def make_bare_origin(tmp_path: Path, *, origin_name: str = "origin.git", clone_name: str = "clone") -> BareOrigin:
    """``git init --bare``, a clone, a baseline commit on ``main``, pushed (Section 10.2 rule 5)."""
    bare, clone = empty_origin_clone(tmp_path, origin_name=origin_name, clone_name=clone_name)
    base = commit_file(clone, "base.txt", "baseline\n", "baseline")
    git(clone, "push", "-q", "origin", "main")
    return BareOrigin(bare=bare, clone=clone, base=base)


@pytest.fixture
def bare_origin(tmp_path: Path) -> BareOrigin:
    """The :func:`make_bare_origin` repository pair, as a fixture."""
    return make_bare_origin(tmp_path)


@pytest.fixture
def pinned_scanner() -> Path:
    """The real gitleaks at the pinned version. Fails (never skips) when it is absent or another version."""
    found = shutil.which("gitleaks")
    if found is None:
        pytest.fail(
            f"gitleaks {GITLEAKS_VERSION} is required for these tests and is not on PATH; run: make install-gitleaks"
        )
    printed = subprocess.run([found, "version"], capture_output=True, text=True, check=False).stdout.strip()
    if printed.removeprefix("v") != GITLEAKS_VERSION:
        pytest.fail(
            f"gitleaks {GITLEAKS_VERSION} is required for these tests, found {printed!r}; run: make install-gitleaks"
        )
    secret_scan.verify_scanner.cache_clear()
    return Path(found)


@pytest.fixture(autouse=True)
def _forget_scanner_verification() -> None:
    """Never let one test's verified scanner path (or a fake) leak into the next test."""
    secret_scan.verify_scanner.cache_clear()


def write_fake_scanner(directory: Path, *, version: str, scan_stderr: str, scan_rc: int = 0) -> None:
    """Put a ``gitleaks`` on ``directory`` that prints ``version`` and answers every scan with ``scan_stderr``.

    The scan writes an empty report and exits ``scan_rc``, so it stands in for the scanner failing
    open (reporting ``0 commits scanned`` and exiting 0).
    """
    script = directory / "gitleaks"
    script.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = "version" ]; then echo "{version}"; exit 0; fi\n'
        'report=""\n'
        'while [ "$#" -gt 0 ]; do\n'
        '  if [ "$1" = "--report-path" ]; then report="$2"; fi\n'
        "  shift\n"
        "done\n"
        'if [ -n "$report" ]; then echo "[]" > "$report"; fi\n'
        f'echo "{scan_stderr}" >&2\n'
        f"exit {scan_rc}\n",
        encoding="utf-8",
    )
    script.chmod(0o755)


@dataclass(frozen=True)
class SeededWorkspace:
    """A devbench workspace around a bare origin and its clone, runnable as a subprocess."""

    root: Path
    clone: Path
    bare: Path
    unit_file: Path
    env: dict[str, str]
    branch: str
    findings_dir: Path

    def run(self, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        """Run ``python -m devbench <args>`` in the workspace."""
        return subprocess.run(
            [sys.executable, "-m", "devbench", *args],
            capture_output=True,
            text=True,
            env=env if env is not None else self.env,
            cwd=self.root,
            check=False,
        )

    @property
    def comments(self) -> str:
        """The work-unit file, which holds every audit comment."""
        return self.unit_file.read_text(encoding="utf-8")

    def stage(self, relpath: str, content: str) -> None:
        """Write and stage ``relpath`` in the clone."""
        path = self.clone / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        git(self.clone, "add", relpath)


def _subprocess_env(root: Path, tmp_path: Path) -> dict[str, str]:
    """The ambient environment without any devbench setting, plus the dummy credentials, workspace and state dir.

    ``XDG_STATE_HOME`` names a directory under ``tmp_path``, never the ambient value. Spec 2 Section 4.15
    (E1-F0-S3-T1) adds a push broker that keeps staging repositories under ``$XDG_STATE_HOME``; no broker
    code exists yet, so this closes the hazard in advance. Once the broker lands, the private directory
    stops a ``devbench git-ops`` subprocess writing that staging state outside the test.
    """
    env = {
        k: v for k, v in os.environ.items() if not k.startswith("DEVBENCH_") and k not in {"GH_TOKEN", "VIRTUAL_ENV"}
    }
    env.update(
        {
            "DEVBENCH_WORKSPACE_ROOT": str(root),
            "DEVBENCH_CONFIG_PATH": str(root / "backlog" / "config" / "devbench.yaml"),
            "DEVBENCH_CLAUDE_MODEL": "test-model",
            "GH_TOKEN": "dummy-token",
            "DEVBENCH_GH_TOKEN_FILE": str(tmp_path / "absent-token-file"),
            "XDG_STATE_HOME": str(tmp_path / "xdg-state"),
        }
    )
    return env


@pytest.fixture
def seed_workspace(bare_origin: BareOrigin, tmp_path: Path) -> Callable[..., SeededWorkspace]:
    """Return a factory that seeds a minimal workspace (Section 10.2 rule 2) around ``bare_origin``.

    ``mode`` is ``"multi-pr"`` (one branch and PR per unit) or ``"single-branch"`` (one shared branch,
    ``defer_pr`` on, for ``git-ops-finalize``). ``status`` is the unit's status in the index and file.
    The clone is checked out on the branch the chosen mode commits to.
    """

    def seed(*, mode: str = "multi-pr", status: str = "in-progress") -> SeededWorkspace:
        root = tmp_path / "ws"
        (root / "backlog" / "config").mkdir(parents=True)
        (root / "repo-a").symlink_to(bare_origin.clone)
        unit_file = root / "backlog" / f"{UNIT_ID}.md"
        unit_file.write_text(
            f"# {UNIT_ID}: Sample Task\n\n## Status: {status}\n\n"
            f"## Target Repository\n\n- **Repo:** `{REPO}`\n\n"
            "## Description\n\nSeeded for the secret-scan tests.\n\n"
            "## Dependencies\n\n| ID | Title | Status |\n|----|-------|--------|\n| none | | |\n\n"
            "## Changes Manifest\n\n| File | Change |\n|------|--------|\n| `src/app.py` | add |\n\n## Comments\n",
            encoding="utf-8",
        )
        (root / "BACKLOG.md").write_text(
            "# Backlog\n\n## Full Work Unit Index\n\n"
            "| ID | Title | Type | Status | Dependencies | Repo | File Path |\n"
            "|----|-------|------|--------|--------------|------|-----------|\n"
            f"| {UNIT_ID} | Sample Task | Task | {status} | None | {REPO} | `backlog/{UNIT_ID}.md` |\n",
            encoding="utf-8",
        )
        git_ops = (
            f"git_ops:\n  single_branch: {SINGLE_BRANCH}\n  defer_pr: true\n"
            if mode == "single-branch"
            else "git_ops:\n  defer_pr: false\n"
        )
        (root / "backlog" / "config" / "devbench.yaml").write_text(
            f"repos:\n  {REPO}:\n    checkout_directory: repo-a\n    default_branch: main\n{git_ops}",
            encoding="utf-8",
        )
        branch = SINGLE_BRANCH if mode == "single-branch" else f"backlog/{UNIT_ID.lower()}"
        git(bare_origin.clone, "checkout", "-q", "-b", branch)
        return SeededWorkspace(
            root=root,
            clone=bare_origin.clone,
            bare=bare_origin.bare,
            unit_file=unit_file,
            env=_subprocess_env(root, tmp_path),
            branch=branch,
            findings_dir=root / ".devbench" / "secret-findings",
        )

    return seed


def assert_secret_absent(
    token: str,
    caplog: pytest.LogCaptureFixture,
    comments: str | Sequence[str],
    stdout: str,
    stderr: str,
    findings_dir: Path | None,
) -> None:
    """Assert ``token`` appears in no captured log record, audit comment, stdout, stderr or findings file.

    Findings files under ``findings_dir`` (when it exists) must also hold only the spec Section 5.7
    keys: a file-level set and, per finding, rule, file, line and commit (AC-41). Every test that
    triggers a finding calls this, in this Task and in later ones.
    """
    channels = {
        "a log record": [record.getMessage() for record in caplog.records] + [caplog.text],
        "an audit comment": [comments] if isinstance(comments, str) else list(comments),
        "stdout": [stdout],
        "stderr": [stderr],
    }
    for channel, texts in channels.items():
        for text in texts:
            assert token not in text, f"the secret value reached {channel}"
    if findings_dir is None or not findings_dir.exists():
        return
    for path in sorted(findings_dir.glob("*.json")):
        raw = path.read_text(encoding="utf-8")
        assert token not in raw, f"the secret value reached the findings file {path.name}"
        document = json.loads(raw)
        extra = set(document) - FINDINGS_FILE_KEYS
        assert not extra, f"{path.name} holds keys outside the Section 5.7 shape: {sorted(extra)}"
        for finding in document.get("findings", []):
            extra = set(finding) - FINDING_KEYS
            assert not extra, f"{path.name} holds finding keys outside the Section 5.7 shape: {sorted(extra)}"
