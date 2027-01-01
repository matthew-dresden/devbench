"""Shared fixtures for the secret-scan integration tests (spec 2, Section 10.2).

* ``bare_origin``: a local bare repository as ``origin``, a clone of it and a pushed baseline.
* ``seed_workspace``: a minimal devbench workspace around that clone, for subprocess runs of
  ``devbench git-ops`` and ``devbench git-ops-finalize`` (rule 2).
* ``pinned_scanner``: the real gitleaks at the pin. It fails, never skips, when the binary is absent
  or another version, so a missing scanner cannot turn the suite green (rule 9).
* ``fake_token`` and ``assert_secret_absent``: tokens built at runtime from a seeded generator so no
  token-shaped literal is committed (rule 8), and the one place that proves a secret value did not
  reach a log record, a log file, an audit comment, stdout, stderr or a findings file (rule 10, AC-41).
* ``isolated_state_home``, ``ScriptedBroker`` and ``install_scripted_broker``: the private broker state
  directory of the running test, and the one scripted stand-in for ``push_broker.client()`` that the
  unit tests of ``git_ops``, ``security`` and the CLI share.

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
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import suite_support
from git_identity import ensure_identity

from devbench import push_broker, secret_scan
from devbench.constants import GITLEAKS_VERSION

TOKEN_ALPHABET = string.ascii_letters + string.digits

#: The keys a findings file may hold (spec Section 5.7). Never the secret, the match, the message,
#: the author, the email, the fingerprint or the entropy.
FINDINGS_FILE_KEYS = frozenset({"unit_id", "attempt", "max_attempts", "source", "history_rewrite_required", "findings"})
FINDING_KEYS = frozenset({"rule_id", "file", "line", "commit"})

UNIT_ID = "EX-F1-S1-T1"
REPO = "org/repo-a"
SINGLE_BRANCH = "feat/combined"

#: The bound, in seconds, that a test passes to ``SeededWorkspace.run`` when the command it runs pushes: a hung push
#: fails the test instead of hanging the suite. Generous, because a run starts git, the scanner and the broker.
SUBPROCESS_TIMEOUT_SECONDS: int = 120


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


def _build_empty_origin_template(directory: Path) -> None:
    """Make the empty ``origin.git`` and its ``clone`` on ``main`` that every pair is a copy of."""
    bare = directory / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    clone = directory / "clone"
    subprocess.run(["git", "clone", "-q", str(bare), str(clone)], check=True, capture_output=True)
    ensure_identity(clone)
    git(clone, "config", "commit.gpgsign", "false")
    git(clone, "checkout", "-q", "-b", "main")


def _build_baseline_origin_template(directory: Path) -> None:
    """Make the pair of :func:`_build_empty_origin_template` with a baseline commit on ``main``, pushed."""
    _build_empty_origin_template(directory)
    clone = directory / "clone"
    (directory / "base").write_text(commit_file(clone, "base.txt", "baseline\n", "baseline"), encoding="utf-8")
    git(clone, "push", "-q", "origin", "main")


def _copy_origin_pair(template: Path, tmp_path: Path, origin_name: str, clone_name: str) -> tuple[Path, Path]:
    bare = suite_support.copy_repository_template(template / "origin.git", tmp_path / origin_name)
    clone = suite_support.copy_repository_template(template / "clone", tmp_path / clone_name, origin=bare)
    return bare, clone


def empty_origin_clone(
    tmp_path: Path, *, origin_name: str = "origin.git", clone_name: str = "clone"
) -> tuple[Path, Path]:
    """An empty bare ``origin`` and a clone of it on ``main``: nothing committed, nothing pushed.

    A plain copy of a template that each worker builds once (``docs/testing.md``). The clone lets git choose the
    identity (the shared helper) and signs nothing, so a host's signing setup never blocks a commit.
    """
    template = suite_support.TEMPLATES.get("empty-origin", _build_empty_origin_template)
    return _copy_origin_pair(template, tmp_path, origin_name, clone_name)


def make_bare_origin(tmp_path: Path, *, origin_name: str = "origin.git", clone_name: str = "clone") -> BareOrigin:
    """A bare origin, a clone, a baseline commit on ``main``, pushed (Section 10.2 rule 5), from a copied template."""
    template = suite_support.TEMPLATES.get("baseline-origin", _build_baseline_origin_template)
    bare, clone = _copy_origin_pair(template, tmp_path, origin_name, clone_name)
    return BareOrigin(bare=bare, clone=clone, base=(template / "base").read_text(encoding="utf-8"))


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

    def run(
        self, *args: str, env: dict[str, str] | None = None, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        """Run ``python -m devbench <args>`` in the workspace; an expired ``timeout`` kills it and raises."""
        return subprocess.run(
            [sys.executable, "-m", "devbench", *args],
            capture_output=True,
            text=True,
            env=env if env is not None else self.env,
            cwd=self.root,
            check=False,
            timeout=timeout,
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

    ``XDG_STATE_HOME`` names a directory under ``tmp_path``, never the ambient value. The in-process push
    broker (spec 2 Section 4.15) keeps staging repositories under ``$XDG_STATE_HOME``; the private directory
    stops a ``devbench`` subprocess that runs the broker in process (no ``DEVBENCH_BROKER_SOCKET``) writing that
    staging state outside the test.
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
def seed_workspace(
    bare_origin: BareOrigin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., SeededWorkspace]]:
    """Return a factory that seeds a minimal workspace (Section 10.2 rule 2) around ``bare_origin``.

    ``mode`` is ``"multi-pr"`` (one branch and PR per unit) or ``"single-branch"`` (one shared branch,
    ``defer_pr`` on, for ``git-ops-finalize``). ``status`` is the unit's status in the index and file.
    The clone is checked out on the branch the chosen mode commits to.

    Four keyword arguments change one thing each and default to the behavior above: ``git_ops_extra`` is
    appended to the ``git_ops:`` block of ``devbench.yaml`` (for example ``"  push_after_commit: false\n"``);
    ``no_output`` makes the unit declare ``## Expected Output: none`` with a no-output sentinel as its only
    Manifest row; ``token`` is the token the broker holds and redacts; ``remote_url`` maps the canonical repo to
    the remote the broker pushes to (default: the bare origin's path).

    Every remote operation of a command run in the workspace goes through a push broker, as it does in an
    agent session: the factory hosts one in the test process and puts its socket and key in the workspace
    environment. The broker's remote is the bare origin, handed to it as its own ``remote_url`` and never
    set through the checkout, and it is stopped when the test ends. Its state directory is the private
    ``XDG_STATE_HOME`` that the suite-wide isolation fixture in ``tests/conftest.py`` creates (short enough
    for a Unix socket path) and removes; it is read here, at fixture setup, so a test that later changes the
    ambient variable cannot move the broker. In production the broker's process is the workspace's own, so
    ``secret_scan.WORKSPACE_ROOT`` there is the seeded workspace; here the broker lives in the test process,
    so it is pointed at the seeded workspace to match.
    """
    servers: list[push_broker.BrokerServer] = []
    broker_state_home = isolated_state_home()

    def seed(
        *,
        mode: str = "multi-pr",
        status: str = "in-progress",
        git_ops_extra: str = "",
        no_output: bool = False,
        token: str = "dummy-token",
        remote_url: Callable[[str], str] | None = None,
    ) -> SeededWorkspace:
        root = tmp_path / "ws"
        (root / "backlog" / "config").mkdir(parents=True)
        (root / "repo-a").symlink_to(bare_origin.clone)
        unit_file = root / "backlog" / f"{UNIT_ID}.md"
        expected_output = "## Expected Output: none\n\n" if no_output else ""
        manifest_row = "| `<verification-only>` | modify |" if no_output else "| `src/app.py` | add |"
        unit_file.write_text(
            f"# {UNIT_ID}: Sample Task\n\n## Status: {status}\n\n{expected_output}"
            f"## Target Repository\n\n- **Repo:** `{REPO}`\n\n"
            "## Description\n\nSeeded for the secret-scan tests.\n\n"
            "## Dependencies\n\n| ID | Title | Status |\n|----|-------|--------|\n| none | | |\n\n"
            f"## Changes Manifest\n\n| File | Change |\n|------|--------|\n{manifest_row}\n\n## Comments\n",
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
        ) + git_ops_extra
        (root / "backlog" / "config" / "devbench.yaml").write_text(
            f"repos:\n  {REPO}:\n    checkout_directory: repo-a\n    default_branch: main\n{git_ops}",
            encoding="utf-8",
        )
        branch = SINGLE_BRANCH if mode == "single-branch" else f"backlog/{UNIT_ID.lower()}"
        git(bare_origin.clone, "checkout", "-q", "-b", branch)
        monkeypatch.setattr(secret_scan, "WORKSPACE_ROOT", root)
        broker = push_broker.Broker(
            repos={REPO: bare_origin.clone},
            token=token,
            state_home=broker_state_home,
            workspace_root=root,
            remote_url=remote_url if remote_url is not None else (lambda _repo: str(bare_origin.bare)),
        )
        server = push_broker.BrokerServer(broker)
        server.start()
        servers.append(server)
        return SeededWorkspace(
            root=root,
            clone=bare_origin.clone,
            bare=bare_origin.bare,
            unit_file=unit_file,
            env={**_subprocess_env(root, tmp_path), **server.environment},
            branch=branch,
            findings_dir=root / ".devbench" / "secret-findings",
        )

    yield seed
    for server in servers:
        server.stop()


def assert_secret_absent(
    token: str,
    caplog: pytest.LogCaptureFixture,
    comments: str | Sequence[str],
    stdout: str,
    stderr: str,
    findings_dir: Path | None,
    *,
    log_files: Sequence[Path] = (),
) -> None:
    """Assert ``token`` appears in no captured log record, log file, audit comment, stdout, stderr or findings file.

    Findings files under ``findings_dir`` (when it exists) must also hold only the spec Section 5.7
    keys: a file-level set and, per finding, rule, file, line and commit (AC-41). Every test that
    triggers a finding calls this, in this Task and in later ones.
    """
    channels = {
        "a log record": [record.getMessage() for record in caplog.records] + [caplog.text],
        "a log file": [path.read_text(encoding="utf-8") for path in log_files],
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


def isolated_state_home() -> Path:
    """The private ``XDG_STATE_HOME`` that the suite-wide ``_isolate_push_broker`` fixture gives the running test.

    The directory is short enough for a Unix socket path and is removed when the test ends, so a test that needs a
    broker's state directory reads it here instead of making another.
    """
    return Path(os.environ["XDG_STATE_HOME"])


GhAnswer = tuple[int, str, str] | Exception


class ScriptedBroker:
    """A stand-in for ``push_broker.client()``: records every typed operation and answers from a script.

    ``gh`` answers ``gh_answers[op]`` or else ``gh_default``; an answer that is an exception is raised.
    ``security_api`` answers ``security_answer``, ``ls_remote`` answers ``listing`` and ``fetch`` names ``staging``.
    ``calls`` holds every operation in order; ``gh_calls``, ``security_calls`` and ``replies`` are its narrower views.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.gh_default: GhAnswer = (0, "", "")
        self.gh_answers: dict[str, GhAnswer] = {}
        self.security_answer: tuple[int, str] = (0, "")
        self.listing = ""
        self.staging = "/nonexistent/staging.git"

    def push(self, repo: str, kind: str, ref: str, expected_sha: str) -> None:
        self.calls.append(("push", repo, kind, ref, expected_sha))

    def mirror_checkpoints(self, repo: str, unit_ids: Sequence[str], snapshot_sha: str) -> None:
        self.calls.append(("mirror_checkpoints", repo, list(unit_ids), snapshot_sha))

    def delete_checkpoint(self, repo: str, unit_id: str) -> None:
        self.calls.append(("delete_checkpoint", repo, unit_id))

    def fetch(self, repo: str, ref: str) -> str:
        self.calls.append(("fetch", repo, ref))
        return self.staging

    def ls_remote(self, repo: str, patterns: Sequence[str]) -> str:
        self.calls.append(("ls_remote", repo, list(patterns)))
        return self.listing

    def gh(self, op: str, params: Mapping[str, Any]) -> tuple[int, str, str]:
        self.calls.append(("gh", op, dict(params)))
        answer = self.gh_answers.get(op, self.gh_default)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def security_api(self, repo: str, endpoint: str, method: str, fields: Mapping[str, str]) -> tuple[int, str]:
        self.calls.append(("security_api", repo, endpoint, method, dict(fields)))
        return self.security_answer

    def reply_review_thread(self, repo: str, pr: int, thread_id: str, body: str) -> None:
        self.calls.append(("reply_review_thread", repo, pr, thread_id, body))

    def operations(self) -> list[str]:
        """The operation names in call order; a ``gh`` call is ``gh:<op>``."""
        return [str(entry[0]) if entry[0] != "gh" else f"gh:{entry[1]}" for entry in self.calls]

    def gh_calls(self) -> list[tuple[str, dict[str, Any]]]:
        """Each ``gh`` call as ``(op, params)``."""
        return [(entry[1], entry[2]) for entry in self.calls if entry[0] == "gh"]

    def security_calls(self) -> list[tuple[str, str, str, dict[str, str]]]:
        """Each ``security_api`` call as ``(repo, endpoint, method, fields)``."""
        return [(entry[1], entry[2], entry[3], entry[4]) for entry in self.calls if entry[0] == "security_api"]

    def replies(self) -> list[tuple[str, int, str, str]]:
        """Each review-thread reply as ``(repo, pr, thread_id, body)``."""
        return [(entry[1], entry[2], entry[3], entry[4]) for entry in self.calls if entry[0] == "reply_review_thread"]


def install_scripted_broker(monkeypatch: pytest.MonkeyPatch) -> ScriptedBroker:
    """Route every ``push_broker.client()`` call of the running test to a fresh :class:`ScriptedBroker`."""
    scripted = ScriptedBroker()
    monkeypatch.setattr(push_broker, "client", lambda: scripted)
    return scripted
