"""Integration tests for the mirror of checkpoint refs to ``origin`` (spec 2 FR-12; AC-14 to AC-23, AC-49, AC-50).

Real and scripted parts, class by class:

* ``TestClaimTimeMirror``, ``TestRefusedMirror``, ``TestDeadBroker`` and ``TestBlockTime`` run ``devbench claim`` and
  ``devbench set-status`` as subprocesses in a seeded single-branch workspace around a local bare repository that acts
  as ``origin``. The push broker the workspace hosts is real, and so are git and the pinned gitleaks it runs: every
  mirrored ref is a real push to the bare repository, and every refusal is a real scan of a real snapshot. Only the
  scanner of ``test_a_missing_scanner...`` is a stand-in, because a missing scanner cannot be real.
* ``TestRefusedMirror`` also drives the stop path with a one-line driver that calls the stop handler's function,
  because the handler itself needs a running orchestrator.
* ``TestConcurrentMirrors`` runs in process: two threads call ``GitOpsService.mirror_checkpoints`` against the same
  hosted broker.
* ``TestFreshCloneRecovery`` is real from end to end and runs the recovery procedure of ``docs/git-ops-modes.md``
  line by line in a fresh clone.
* ``TestEveryTddPhaseIsMirrored`` (AC-52, AC-53) runs ``devbench log-tdd`` as a subprocess in the same kind of seeded
  workspace: the real broker, git and the pinned gitleaks, with a dead broker for the failure row.

Every subprocess run is bounded by ``SUBPROCESS_TIMEOUT_SECONDS``, so a hung command fails the test instead of
hanging the suite. No test waits for real time or starts a process other than the command or driver under test, git
and the scanner the broker runs.
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from functools import reduce
from pathlib import Path

import pytest
from git_identity import ensure_identity
from test_docs.test_push_safety_docs import recovery_block_lines
from test_integration.conftest import (
    FINDINGS_FILE_KEYS,
    REPO,
    SUBPROCESS_TIMEOUT_SECONDS,
    UNIT_ID,
    SeededWorkspace,
    assert_secret_absent,
    commit_file,
    fake_token,
    git,
    remote_refs,
    write_fake_scanner,
)
from test_integration.test_push_after_commit import SECOND_UNIT_ID, _add_second_unit

from devbench import config, secret_scan
from devbench.constants import (
    BROKER_KEY_ENV_VAR,
    BROKER_SOCKET_ENV_VAR,
    CHECKPOINT_MIRROR_FAILED_TAG,
    CHECKPOINT_MIRROR_REFUSED_TAG,
    SECRET_SCAN_PENDING_TAG,
)
from devbench.git_quarantine import checkpoint_work_for
from devbench.github import git_ops as git_ops_module
from devbench.github.git_ops import GitOpsService

REPO_ROOT = Path(__file__).resolve().parents[2]
TRACKED_FILE = "base.txt"
UNTRACKED_FILE = "src/app.py"
CHECKPOINT_PREFIX = "refs/devbench/checkpoint/"
FIRST_REF = f"{CHECKPOINT_PREFIX}{UNIT_ID}"
FINDINGS_RELATIVE = f".devbench/secret-findings/{UNIT_ID}-checkpoint-1.json"

#: Releases the in-flight unit exactly as the stop handler of ``devbench start`` does: find the in-progress unit, then
#: call the function the handler calls. Logging is switched on so that the INFO lines of a mirror are on stderr.
STOP_DRIVER = (
    "import logging\n"
    "logging.basicConfig(level=logging.INFO)\n"
    "from devbench import cli\n"
    "units = cli.BacklogParser(backlog_root=cli.BACKLOG_ROOT, backlog_index=cli.BACKLOG_INDEX).parse_index()\n"
    "cli._requeue_in_flight_wu(cli._find_in_flight_wu(units), session_name='stop-test')\n"
)


def _set_status(ws: SeededWorkspace, unit_file: Path, unit_id: str, status: str) -> None:
    """Move a unit to *status* in its file and in its BACKLOG row, as ``set-status`` does."""
    unit_file.write_text(
        unit_file.read_text(encoding="utf-8").replace("## Status: in-progress", f"## Status: {status}")
    )
    index = ws.root / "BACKLOG.md"
    index.write_text(
        index.read_text(encoding="utf-8").replace(
            f"| {unit_id} | Sample Task | Task | in-progress |", f"| {unit_id} | Sample Task | Task | {status} |"
        ),
        encoding="utf-8",
    )


def _declare_files(unit_file: Path, *files: str) -> None:
    """Replace the single Manifest row of a seeded unit with one row per file."""
    rows = "".join(f"| `{name}` | modify |\n" for name in files)
    text = unit_file.read_text(encoding="utf-8")
    unit_file.write_text(
        re.sub(r"(\| File \| Change \|\n\|[-| ]+\|\n)(\|[^\n]*\n)+", lambda m: m.group(1) + rows, text)
    )


def _name_the_checkout(ws: SeededWorkspace, unit_file: Path) -> None:
    """Add the ``Local path:`` line naming the clone, which block-time cleanup requires."""
    unit_file.write_text(
        unit_file.read_text(encoding="utf-8").replace(
            f"- **Repo:** `{REPO}`\n", f"- **Repo:** `{REPO}`\n- **Local path:** `{ws.clone}`\n"
        ),
        encoding="utf-8",
    )


def _two_units(seed_workspace: Callable[..., SeededWorkspace], **seed_options: str) -> tuple[SeededWorkspace, Path]:
    """Unit A in progress and owning ``base.txt`` and ``src/app.py``, unit B in the queue owning ``src/other.py``.

    The checkout holds A's work: a modified tracked file and an untracked file. Returns the workspace and B's file.
    """
    ws = seed_workspace(mode="single-branch", **seed_options)
    second_file = _add_second_unit(ws)
    _declare_files(ws.unit_file, TRACKED_FILE, UNTRACKED_FILE)
    _set_status(ws, second_file, SECOND_UNIT_ID, "in-queue")
    (ws.clone / TRACKED_FILE).write_text("work of A\n", encoding="utf-8")
    (ws.clone / "src").mkdir(exist_ok=True)
    (ws.clone / UNTRACKED_FILE).write_text("VALUE = 1\n", encoding="utf-8")
    return ws, second_file


def _claim(ws: SeededWorkspace, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run ``devbench claim`` for unit B, bounded by the shared timeout."""
    return ws.run("claim", SECOND_UNIT_ID, env=env, timeout=SUBPROCESS_TIMEOUT_SECONDS)


def _stop(ws: SeededWorkspace) -> subprocess.CompletedProcess[str]:
    """Run the stop driver in the workspace, bounded by the shared timeout."""
    return subprocess.run(
        [sys.executable, "-c", STOP_DRIVER],
        capture_output=True,
        text=True,
        env=ws.env,
        cwd=ws.root,
        check=False,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
    )


def _checkpoint_refs(bare: Path) -> dict[str, str]:
    """Every ref of the ``refs/devbench/`` namespace the bare repository advertises."""
    return {ref: sha for ref, sha in remote_refs(bare).items() if ref.startswith("refs/devbench/")}


def _branch_heads(bare: Path) -> dict[str, str]:
    return {ref: sha for ref, sha in remote_refs(bare).items() if ref.startswith("refs/heads/")}


def _messages(unit_file: Path) -> list[str]:
    """The audit comments of a unit file with their ``[<time>] [<agent>]`` prefix removed, oldest first."""
    return [
        line.split("] ", 2)[2]
        for line in unit_file.read_text(encoding="utf-8").partition("## Comments")[2].splitlines()
        if line.startswith("[")
    ]


def _advance_main_on_origin(ws: SeededWorkspace) -> None:
    """Move ``main`` on the bare repository one commit ahead, so that the checkout's ``main`` has diverged from it."""
    main = git(ws.bare, "rev-parse", "refs/heads/main")
    tree = git(ws.bare, "rev-parse", "refs/heads/main^{tree}")
    ensure_identity(ws.bare)
    advanced = git(ws.bare, "commit-tree", tree, "-p", main, "-m", "advance main elsewhere")
    git(ws.bare, "update-ref", "refs/heads/main", advanced)


@pytest.mark.integration
@pytest.mark.usefixtures("pinned_scanner")
class TestClaimTimeMirror:
    """A claim snapshots the work it displaces and mirrors the snapshot: AC-14, AC-15, AC-19."""

    def test_a_claim_mirrors_the_displaced_work_and_moves_no_branch(
        self, seed_workspace: Callable[..., SeededWorkspace]
    ) -> None:
        """AC-14 and AC-19: A's ref reaches ``origin`` equal to the local ref, holds both files, and no head moves.

        The default is on (the key is absent). Before the claim ``main`` on ``origin`` is advanced from outside, so
        the checkout's ``main`` has diverged: a force or a prune in the broker's request would change a head.
        """
        ws, _ = _two_units(seed_workspace)
        _advance_main_on_origin(ws)
        heads_before = _branch_heads(ws.bare)

        result = _claim(ws)

        assert result.returncode == 0, result.stdout + result.stderr
        local = git(ws.clone, "rev-parse", FIRST_REF)
        assert _checkpoint_refs(ws.bare) == {FIRST_REF: local}
        assert git(ws.clone, "show", f"{local}:{TRACKED_FILE}") == "work of A"
        assert git(ws.clone, "show", f"{local}:{UNTRACKED_FILE}") == "VALUE = 1"
        assert _branch_heads(ws.bare) == heads_before
        assert f"[CHECKPOINT_MIRRORED] ['{UNIT_ID}'] -> origin" in result.stderr

    def test_with_the_toggle_off_nothing_is_mirrored_and_the_local_ref_is_kept(
        self, seed_workspace: Callable[..., SeededWorkspace]
    ) -> None:
        """AC-15: ``push_checkpoints: false`` leaves ``origin`` with no checkpoint ref and keeps the local one."""
        ws, _ = _two_units(seed_workspace, git_ops_extra="  push_checkpoints: false\n")

        result = _claim(ws)

        assert result.returncode == 0, result.stdout + result.stderr
        assert _checkpoint_refs(ws.bare) == {}
        assert git(ws.clone, "rev-parse", "--verify", FIRST_REF)
        assert "[CHECKPOINT_MIRROR" not in result.stderr


@pytest.mark.integration
@pytest.mark.usefixtures("pinned_scanner")
class TestRefusedMirror:
    """A snapshot holding a secret, or a scanner that cannot be used, mirrors nothing: AC-49 and AC-50."""

    @staticmethod
    def _plant_secret(ws: SeededWorkspace, token: str) -> None:
        (ws.clone / UNTRACKED_FILE).write_text(f'TOKEN = "{token}"\n', encoding="utf-8")

    @staticmethod
    def _assert_findings_recorded(ws: SeededWorkspace) -> None:
        document = json.loads((ws.root / FINDINGS_RELATIVE).read_text(encoding="utf-8"))
        assert set(document) == FINDINGS_FILE_KEYS
        assert document["unit_id"] == UNIT_ID
        assert document["source"] == "checkpoint"
        assert document["history_rewrite_required"] is False
        assert [finding["file"] for finding in document["findings"]] == [UNTRACKED_FILE]
        pending = [m for m in _messages(ws.unit_file) if m.startswith(SECRET_SCAN_PENDING_TAG)]
        assert len(pending) == 1
        assert pending[0].startswith(f"{SECRET_SCAN_PENDING_TAG} findings={FINDINGS_RELATIVE}: ")

    def test_a_claim_over_a_secret_pushes_nothing_writes_the_findings_and_still_succeeds(
        self, seed_workspace: Callable[..., SeededWorkspace], caplog: pytest.LogCaptureFixture
    ) -> None:
        """AC-49 at claim time: refused, the work still moves aside, the owner is told, the token appears nowhere."""
        token = fake_token(3)
        ws, _ = _two_units(seed_workspace)
        self._plant_secret(ws, token)

        result = _claim(ws)

        assert result.returncode == 0, result.stdout + result.stderr
        assert _checkpoint_refs(ws.bare) == {}
        assert git(ws.clone, "rev-parse", "--verify", FIRST_REF)
        assert CHECKPOINT_MIRROR_REFUSED_TAG in result.stderr
        self._assert_findings_recorded(ws)
        assert_secret_absent(token, caplog, ws.comments, result.stdout, result.stderr, ws.findings_dir)

    def test_a_stop_over_a_secret_pushes_nothing_writes_the_findings_and_releases_the_unit(
        self, seed_workspace: Callable[..., SeededWorkspace], caplog: pytest.LogCaptureFixture
    ) -> None:
        """AC-49 at stop time: the same refusal, and the unit is back in the queue."""
        token = fake_token(4)
        ws, _ = _two_units(seed_workspace)
        self._plant_secret(ws, token)

        result = _stop(ws)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "## Status: in-queue" in ws.comments
        assert _checkpoint_refs(ws.bare) == {}
        assert git(ws.clone, "rev-parse", "--verify", FIRST_REF)
        assert CHECKPOINT_MIRROR_REFUSED_TAG in result.stderr
        self._assert_findings_recorded(ws)
        assert_secret_absent(token, caplog, ws.comments, result.stdout, result.stderr, ws.findings_dir)

    def test_a_missing_scanner_is_a_refusal_with_no_findings_file(
        self, seed_workspace: Callable[..., SeededWorkspace], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC-50: a scanner of the wrong version refuses the mirror; the claim succeeds and no file is written."""
        ws, _ = _two_units(seed_workspace)
        fake_bin = tmp_path / "wrong-scanner"
        fake_bin.mkdir()
        write_fake_scanner(fake_bin, version="0.0.1", scan_stderr="")
        monkeypatch.setenv("PATH", f"{fake_bin}:{ws.env['PATH']}")
        secret_scan.verify_scanner.cache_clear()

        result = _claim(ws)

        assert result.returncode == 0, result.stdout + result.stderr
        assert f"{CHECKPOINT_MIRROR_REFUSED_TAG} ['{UNIT_ID}']: secret scanner unavailable:" in result.stderr
        assert _checkpoint_refs(ws.bare) == {}
        assert git(ws.clone, "rev-parse", "--verify", FIRST_REF)
        assert not ws.findings_dir.exists()


@pytest.mark.integration
@pytest.mark.usefixtures("pinned_scanner")
class TestDeadBroker:
    """The inverted reading of the broker rule: a broker nobody listens to never stops a claim: AC-60."""

    def test_a_claim_with_a_dead_broker_warns_quarantines_and_succeeds(
        self, seed_workspace: Callable[..., SeededWorkspace], tmp_path: Path
    ) -> None:
        """Exit 0, the warning names the failure and not the socket, the quarantine ran and the local ref exists."""
        ws, second_file = _two_units(seed_workspace)
        dead_socket = tmp_path / "nobody-listens.sock"

        result = _claim(ws, env={**ws.env, BROKER_SOCKET_ENV_VAR: str(dead_socket)})

        assert result.returncode == 0, result.stdout + result.stderr
        assert CHECKPOINT_MIRROR_FAILED_TAG in result.stderr
        assert "[BROKER_UNAVAILABLE]" in result.stderr
        assert str(dead_socket) not in result.stderr
        assert "## Status: in-progress" in second_file.read_text(encoding="utf-8")
        assert "devbench-quarantine:" in git(ws.clone, "stash", "list")
        assert git(ws.clone, "rev-parse", "--verify", FIRST_REF)
        assert _checkpoint_refs(ws.bare) == {}


@pytest.mark.integration
@pytest.mark.usefixtures("pinned_scanner")
class TestBlockTime:
    """Blocking a unit snapshots and mirrors its work before the stash: AC-21."""

    def test_blocking_a_unit_mirrors_its_work_before_the_tree_is_cleared(
        self, seed_workspace: Callable[..., SeededWorkspace]
    ) -> None:
        ws, _ = _two_units(seed_workspace)
        _name_the_checkout(ws, ws.unit_file)

        result = ws.run("set-status", UNIT_ID, "blocked", timeout=SUBPROCESS_TIMEOUT_SECONDS)

        assert result.returncode == 0, result.stdout + result.stderr
        mirrored = _checkpoint_refs(ws.bare)
        assert set(mirrored) == {FIRST_REF}
        assert git(ws.bare, "show", f"{mirrored[FIRST_REF]}:{TRACKED_FILE}") == "work of A"
        assert git(ws.bare, "show", f"{mirrored[FIRST_REF]}:{UNTRACKED_FILE}") == "VALUE = 1"
        assert "devbench-quarantine:" in git(ws.clone, "stash", "list")
        assert git(ws.clone, "status", "--porcelain") == ""


@pytest.mark.integration
@pytest.mark.usefixtures("pinned_scanner")
class TestConcurrentMirrors:
    """Two mirrors against one origin both land: AC-18 (the mirror half, in process)."""

    def test_two_units_mirrored_at_once_both_reach_origin_and_equal_their_local_refs(
        self, seed_workspace: Callable[..., SeededWorkspace], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ws = seed_workspace(mode="single-branch")
        monkeypatch.setenv(BROKER_SOCKET_ENV_VAR, ws.env[BROKER_SOCKET_ENV_VAR])
        monkeypatch.setenv(BROKER_KEY_ENV_VAR, ws.env[BROKER_KEY_ENV_VAR])
        monkeypatch.setattr(config, "ALLOWED_REPOS", frozenset({*config.ALLOWED_REPOS, REPO}))
        # git_ops binds REPO_LOCAL_PATHS at import, and four test files reload devbench.config:
        # patch the name that git_ops reads.
        monkeypatch.setitem(git_ops_module.REPO_LOCAL_PATHS, REPO, ws.clone)
        (ws.clone / TRACKED_FILE).write_text("work of A\n", encoding="utf-8")
        assert checkpoint_work_for(ws.clone, ["A"]) is not None
        (ws.clone / TRACKED_FILE).write_text("work of B\n", encoding="utf-8")
        assert checkpoint_work_for(ws.clone, ["B"]) is not None
        barrier = threading.Barrier(2)
        failures: list[BaseException] = []

        def mirror(unit_id: str) -> None:
            try:
                barrier.wait(timeout=SUBPROCESS_TIMEOUT_SECONDS)
                GitOpsService().mirror_checkpoints(REPO, ws.clone, [unit_id], timeout=SUBPROCESS_TIMEOUT_SECONDS)
            except BaseException as exc:
                failures.append(exc)

        threads = [threading.Thread(target=mirror, args=(unit_id,), daemon=True) for unit_id in ("A", "B")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=SUBPROCESS_TIMEOUT_SECONDS)

        assert not any(thread.is_alive() for thread in threads)
        assert failures == []
        assert _checkpoint_refs(ws.bare) == {
            f"{CHECKPOINT_PREFIX}A": git(ws.clone, "rev-parse", f"{CHECKPOINT_PREFIX}A"),
            f"{CHECKPOINT_PREFIX}B": git(ws.clone, "rev-parse", f"{CHECKPOINT_PREFIX}B"),
        }


def _recovery_commands(page: str, values: dict[str, str]) -> list[list[str]]:
    """The lines of the documented recovery block as argument lists, with every placeholder replaced.

    The block is extracted from *page* by the function the docs tests use, so the lines that run here are the lines
    the page documents. Each line must be a plain ``git`` command, and a placeholder that *values* does not name fails
    the extraction with the line that holds it.
    """
    commands = []
    for line in recovery_block_lines(page):
        argv = shlex.split(line)
        assert argv[:1] == ["git"], f"a recovery line is not a plain git command: {line!r}"
        argv = [reduce(lambda word, item: word.replace(*item), values.items(), word) for word in argv]
        left = [word for word in argv if re.search(r"<[A-Za-z-]+>", word)]
        assert not left, f"a placeholder is left unsubstituted in {line!r}: {left}"
        commands.append(argv)
    return commands


@pytest.mark.integration
@pytest.mark.usefixtures("pinned_scanner")
class TestFreshCloneRecovery:
    """The documented recovery procedure restores an unfinished unit in a fresh clone: AC-23."""

    def test_the_recovery_block_restores_the_work_the_branch_and_nothing_ignored(
        self, seed_workspace: Callable[..., SeededWorkspace], tmp_path: Path
    ) -> None:
        """Stop a unit holding every kind of work, delete the machine's clone, then run the page's block line by line.

        The clone holds an unpushed commit, a modified tracked file, a staged new file, an untracked new file and an
        ignored ``.env`` holding a token. After the recovery the three work files are byte for byte what they were,
        the unpushed commit is the tip of the recovered branch, ``.env`` is nowhere, and ``origin`` holds one new ref
        and no moved branch.
        """
        ws = seed_workspace(mode="single-branch")
        token = fake_token(5)
        commit_file(ws.clone, ".gitignore", ".env\n", "ignore the environment file")
        unpushed = commit_file(ws.clone, "src/committed.py", "COMMITTED = 1\n", "unpushed unit work")
        work = {TRACKED_FILE: "work of A\n", "src/staged.py": "STAGED = 1\n", UNTRACKED_FILE: "VALUE = 1\n"}
        for name, content in work.items():
            (ws.clone / name).parent.mkdir(parents=True, exist_ok=True)
            (ws.clone / name).write_text(content, encoding="utf-8")
        git(ws.clone, "add", "src/staged.py")
        (ws.clone / ".env").write_text(f"TOKEN={token}\n", encoding="utf-8")
        heads_before = _branch_heads(ws.bare)

        stopped = _stop(ws)

        assert stopped.returncode == 0, stopped.stdout + stopped.stderr
        assert (ws.clone / ".env").exists()
        assert set(_checkpoint_refs(ws.bare)) == {FIRST_REF}
        assert _branch_heads(ws.bare) == heads_before
        snapshot_files = git(ws.bare, "ls-tree", "-r", "--name-only", FIRST_REF).splitlines()
        assert ".env" not in snapshot_files
        shutil.rmtree(ws.clone)

        recovered = tmp_path / "recovered"
        values = {"<origin-url>": str(ws.bare), "<dir>": str(recovered), "<branch>": "recovered", "<unit-id>": UNIT_ID}
        page = (REPO_ROOT / "docs" / "git-ops-modes.md").read_text(encoding="utf-8")
        for argv in _recovery_commands(page, values):
            line = subprocess.run(
                argv, capture_output=True, text=True, check=False, cwd=tmp_path, timeout=SUBPROCESS_TIMEOUT_SECONDS
            )
            assert line.returncode == 0, f"the recovery line {shlex.join(argv)!r} failed: {line.stderr}"

        for name, content in work.items():
            assert (recovered / name).read_text(encoding="utf-8") == content
        assert not (recovered / ".env").exists()
        assert git(recovered, "rev-parse", "HEAD") == unpushed
        assert git(recovered, "rev-parse", "--abbrev-ref", "HEAD") == "recovered"
        assert _branch_heads(ws.bare) == heads_before


def _seed_remote_checkpoints(ws: SeededWorkspace, *unit_ids: str) -> dict[str, str]:
    """Write one local checkpoint ref per unit from the checkout's work and push each to ``origin``.

    Returns the checkpoint refs ``origin`` holds afterwards. Only git runs: the commands under test are not involved.
    """
    ensure_identity(ws.clone)
    (ws.clone / TRACKED_FILE).write_text("work of A\n", encoding="utf-8")
    assert checkpoint_work_for(ws.clone, list(unit_ids)) is not None
    for unit_id in unit_ids:
        ref = f"{CHECKPOINT_PREFIX}{unit_id}"
        subprocess.run(
            ["git", "-C", str(ws.clone), "push", "--quiet", str(ws.bare), f"{ref}:{ref}"],
            check=True,
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT_SECONDS,
        )
    return _checkpoint_refs(ws.bare)


@pytest.mark.integration
@pytest.mark.usefixtures("pinned_scanner")
class TestAFinishedUnitReleasesItsRemoteRef:
    """The two commands that are proved as processes: ``set-status <id> done`` and ``decline``.

    Each runs the real command against a seeded workspace whose ``origin`` holds the checkpoint refs of two units.
    The line of the delete is read from standard error, where the CLI writes its log.
    """

    @pytest.mark.parametrize(
        ("argv", "status", "stdout"),
        [
            pytest.param(("set-status", UNIT_ID, "done"), "done", f"Set {UNIT_ID} to done\n", id="set-status-done"),
            pytest.param(
                ("decline", UNIT_ID, "--reason", "scope determined unnecessary"),
                "declined",
                json.dumps({"task_id": UNIT_ID, "status": "declined", "reason": "scope determined unnecessary"}) + "\n",
                id="decline",
            ),
        ],
    )
    def test_only_the_ref_of_the_finished_unit_leaves_origin_and_the_local_ref_stays(
        self,
        seed_workspace: Callable[..., SeededWorkspace],
        caplog: pytest.LogCaptureFixture,
        argv: tuple[str, ...],
        status: str,
        stdout: str,
    ) -> None:
        token = fake_token(6)
        ws = seed_workspace(mode="single-branch")
        _add_second_unit(ws)
        before = _seed_remote_checkpoints(ws, UNIT_ID, SECOND_UNIT_ID)
        heads_before = _branch_heads(ws.bare)
        local = git(ws.clone, "rev-parse", FIRST_REF)

        result = ws.run(*argv, env={**ws.env, "GH_TOKEN": token}, timeout=SUBPROCESS_TIMEOUT_SECONDS)

        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout == stdout
        assert f"## Status: {status}" in ws.comments
        assert set(before) == {FIRST_REF, f"{CHECKPOINT_PREFIX}{SECOND_UNIT_ID}"}
        assert _checkpoint_refs(ws.bare) == {ref: sha for ref, sha in before.items() if ref != FIRST_REF}
        assert _branch_heads(ws.bare) == heads_before
        assert git(ws.clone, "rev-parse", "--verify", FIRST_REF) == local
        assert result.stderr.count("[CHECKPOINT_REMOTE_") == 1
        assert f"[CHECKPOINT_REMOTE_DELETED] {UNIT_ID}" in result.stderr
        assert_secret_absent(token, caplog, ws.comments, result.stdout, result.stderr, ws.findings_dir)


TDD_SECTION = "## TDD Cycle Log"


def _with_tdd_section(unit_file: Path) -> None:
    """Add the empty ``## TDD Cycle Log`` section before ``## Comments`` when the unit file has none.

    The seeded unit file has no such section, and ``log-tdd`` fails fast without it.
    """
    text = unit_file.read_text(encoding="utf-8")
    if TDD_SECTION not in text:
        unit_file.write_text(text.replace("## Comments\n", f"{TDD_SECTION}\n\n## Comments\n", 1), encoding="utf-8")


def _log_tdd(
    ws: SeededWorkspace, unit_id: str, phase: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``devbench log-tdd <unit_id> <phase>`` in the workspace, bounded by the shared timeout."""
    return ws.run("log-tdd", unit_id, phase, f"{phase.lower()} done", env=env, timeout=SUBPROCESS_TIMEOUT_SECONDS)


def _assert_the_json_line(result: subprocess.CompletedProcess[str], unit_id: str, phase: str) -> None:
    """The run exited 0 and printed exactly one line, the JSON object naming the unit as typed and the phase."""
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == json.dumps({"unit_id": unit_id, "phase": phase}) + "\n"


@pytest.mark.integration
@pytest.mark.usefixtures("pinned_scanner")
class TestEveryTddPhaseIsMirrored:
    """``devbench log-tdd`` snapshots the checkout and mirrors the snapshot once its line is printed: AC-52 and AC-53.

    Every test runs the real command as a subprocess in a seeded single-branch workspace, with the push broker the
    workspace hosts. The processes each test starts are the ``devbench log-tdd`` subprocess (one per run) and git in
    that subprocess and in the test; the pinned gitleaks scan the broker runs for each push is started only by the
    tests whose mirror reaches the broker.
    """

    def test_each_phase_entry_mirrors_the_checkpoint(self, seed_workspace: Callable[..., SeededWorkspace]) -> None:
        """AC-52: after ``RED``, ``GREEN`` and ``REFACTOR`` the ref of ``origin`` equals the local ref and its tree.

        The ``GREEN`` entry types the unit id in lower case: the output echoes it as typed, and the only checkpoint
        ref, local and remote, is the one of the id the backlog holds. Each run leaves the checkout's status, its
        ``HEAD``, its stash and the branches of ``origin`` as they were. The unit file is outside the checkout, so no
        path of the status is allowed to differ.
        """
        ws = seed_workspace(mode="single-branch")
        _with_tdd_section(ws.unit_file)
        heads_before = _branch_heads(ws.bare)
        head_before = git(ws.clone, "rev-parse", "HEAD")
        phases = (
            ("RED", UNIT_ID, "value = 1\n"),
            ("GREEN", UNIT_ID.lower(), "value = 2\n"),
            ("REFACTOR", UNIT_ID, "value = 3\n"),
        )
        snapshots = []

        for phase, typed_id, content in phases:
            (ws.clone / TRACKED_FILE).write_text(content, encoding="utf-8")
            status_before = git(ws.clone, "status", "--porcelain")

            result = _log_tdd(ws, typed_id, phase)

            _assert_the_json_line(result, typed_id, phase)
            local = git(ws.clone, "rev-parse", FIRST_REF)
            snapshots.append(local)
            assert git(ws.clone, "for-each-ref", "--format=%(refname)", CHECKPOINT_PREFIX) == FIRST_REF
            assert _checkpoint_refs(ws.bare) == {FIRST_REF: local}
            assert git(ws.clone, "show", f"{local}:{TRACKED_FILE}") == content.strip()
            assert git(ws.clone, "stash", "list") == ""
            assert git(ws.clone, "status", "--porcelain") == status_before
            assert git(ws.clone, "rev-parse", "HEAD") == head_before
            assert _branch_heads(ws.bare) == heads_before

        assert len(set(snapshots)) == len(phases)
        assert (
            ws.comments.count("- [RED] ") == ws.comments.count("- [GREEN] ") == ws.comments.count("- [REFACTOR] ") == 1
        )

    def test_push_checkpoints_false_keeps_the_ref_local(self, seed_workspace: Callable[..., SeededWorkspace]) -> None:
        """AC-52: with ``push_checkpoints: false`` the local ref holds the current file and ``origin`` has none."""
        ws = seed_workspace(mode="single-branch", git_ops_extra="  push_checkpoints: false\n")
        _with_tdd_section(ws.unit_file)
        (ws.clone / TRACKED_FILE).write_text("value = 1\n", encoding="utf-8")

        result = _log_tdd(ws, UNIT_ID, "RED")

        _assert_the_json_line(result, UNIT_ID, "RED")
        local = git(ws.clone, "rev-parse", FIRST_REF)
        assert git(ws.clone, "show", f"{local}:{TRACKED_FILE}") == "value = 1"
        assert _checkpoint_refs(ws.bare) == {}
        assert "[CHECKPOINT_MIRROR" not in result.stderr

    def test_a_dead_broker_never_fails_log_tdd(
        self, seed_workspace: Callable[..., SeededWorkspace], tmp_path: Path
    ) -> None:
        """AC-53 (the ``log-tdd`` half): a broker nobody listens to is a warning; the exit code and the line stay.

        The warning names the failure and not the socket. The snapshot is still written locally, and ``origin`` gets
        nothing.
        """
        ws = seed_workspace(mode="single-branch")
        _with_tdd_section(ws.unit_file)
        (ws.clone / TRACKED_FILE).write_text("value = 1\n", encoding="utf-8")
        dead_socket = tmp_path / "nobody-listens.sock"

        result = _log_tdd(ws, UNIT_ID, "RED", env={**ws.env, BROKER_SOCKET_ENV_VAR: str(dead_socket)})

        _assert_the_json_line(result, UNIT_ID, "RED")
        assert CHECKPOINT_MIRROR_FAILED_TAG in result.stderr
        assert str(dead_socket) not in result.stderr
        local = git(ws.clone, "rev-parse", FIRST_REF)
        assert git(ws.clone, "show", f"{local}:{TRACKED_FILE}") == "value = 1"
        assert _checkpoint_refs(ws.bare) == {}

    def test_a_repeated_secret_is_reported_once(
        self, seed_workspace: Callable[..., SeededWorkspace], caplog: pytest.LogCaptureFixture
    ) -> None:
        """AC-49 at ``log-tdd`` time: the refusal of an unchanged secret writes one findings file and one comment.

        Two entries with no change of the tree between them are both refused, both exit 0 and print their line, and
        the token reaches neither an output, the unit file nor the findings file.
        """
        token = fake_token(8)
        ws = seed_workspace(mode="single-branch")
        _with_tdd_section(ws.unit_file)
        (ws.clone / TRACKED_FILE).write_text(f'TOKEN = "{token}"\n', encoding="utf-8")

        first = _log_tdd(ws, UNIT_ID, "RED")
        second = _log_tdd(ws, UNIT_ID, "RED")

        _assert_the_json_line(first, UNIT_ID, "RED")
        _assert_the_json_line(second, UNIT_ID, "RED")
        assert CHECKPOINT_MIRROR_REFUSED_TAG in first.stderr
        assert CHECKPOINT_MIRROR_REFUSED_TAG in second.stderr
        assert _checkpoint_refs(ws.bare) == {}
        assert [path.name for path in ws.findings_dir.iterdir()] == [f"{UNIT_ID}-checkpoint-1.json"]
        assert len([m for m in _messages(ws.unit_file) if m.startswith(SECRET_SCAN_PENDING_TAG)]) == 1
        assert_secret_absent(
            token, caplog, ws.comments, first.stdout + second.stdout, first.stderr + second.stderr, ws.findings_dir
        )
