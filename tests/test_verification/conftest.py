"""Fixtures shared by the verification tests."""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import signal
import subprocess
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from test_verification import surfaces

from devbench.config_loader import load_runtime_config
from devbench.verification.store import RecordStore

WAIT_SECONDS = 30
WAIT_LOOPS = 1500
BLOCKED_SECONDS = 5
FIRST_UNIT = surfaces.UNIT_ID
SECOND_UNIT = "EX-F1-S1-T2"


def sh(script: str) -> str:
    """A command line that runs ``script`` in ``sh``."""
    return f"sh -c {shlex.quote(script)}"


def count_to(counter: Path) -> str:
    return sh(f"echo run >> {counter}")


def wait_for(path: Path) -> str:
    """Shell text that waits (bounded) for ``path`` to appear and fails when it never does."""
    return f"n=0; while [ ! -e {path} ] && [ $n -lt {WAIT_LOOPS} ]; do sleep 0.02; n=$((n+1)); done; [ -e {path} ]"


def executions(counter: Path) -> int:
    return counter.read_text(encoding="utf-8").count("\n") if counter.exists() else 0


def make_a_pipe(path: Path) -> None:
    os.mkfifo(path)


def make_a_directory(path: Path) -> None:
    path.mkdir()


def make_a_link_to_an_endless_device(path: Path) -> None:
    path.symlink_to("/dev/zero")


def make_a_link_to_itself(path: Path) -> None:
    path.symlink_to(path.name)


# What a key file can be that is not a regular file: how to make it, and what the refusal says about it.
ODD_KEY_FILES: dict[str, tuple[Callable[[Path], None], str]] = {
    "a-pipe": (make_a_pipe, "is not a regular file"),
    "a-directory": (make_a_directory, "is not a regular file"),
    "a-link-to-a-device": (make_a_link_to_an_endless_device, "is not a regular file"),
    "a-link-to-itself": (make_a_link_to_itself, "could not be read"),
}


@contextlib.contextmanager
def bounded() -> Iterator[None]:
    """Fail the block that follows when it blocks or never ends, instead of hanging the run."""

    def expired(signum: int, frame: object) -> None:
        raise AssertionError(f"still running after {BLOCKED_SECONDS} seconds")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(BLOCKED_SECONDS)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def stop_the_group_if_it_is_ours(group: int, token: str) -> None:
    """SIGKILL process group ``group`` only when its leader's command line holds ``token``, a text the test made up.

    A group id read from a file can be reused by an unrelated process once ours has ended; that one is never signalled.
    """
    listed = subprocess.run(["ps", "-o", "command=", "-p", str(group)], capture_output=True, text=True, check=False)
    if token in listed.stdout:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(group, signal.SIGKILL)


@pytest.fixture
def usual_umask() -> Iterator[None]:
    """Run with the umask most users have, so that a mode left to the umask shows in the test."""
    previous = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(previous)


@pytest.fixture
def golden() -> Callable[[str], str]:
    """Read a golden file by name: the rendering of a surface at the commit before the feature."""

    def read(name: str) -> str:
        return (surfaces.GOLDENS_DIR / name).read_text(encoding="utf-8")

    return read


@pytest.fixture
def process_is_running() -> Callable[[int], bool]:
    """Whether a process exists and is not a zombie (a killed process is a zombie until its parent reaps it)."""

    def check(pid: int) -> bool:
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
        return bool(state.stdout.strip()) and not state.stdout.strip().startswith("Z")

    return check


@pytest.fixture
def record_store(tmp_path: Path) -> RecordStore:
    """A record store beside, not inside, any repository a test hashes."""
    return RecordStore(tmp_path / "records")


@dataclass(frozen=True)
class VerificationWorkspace:
    """A devbench workspace whose one checkout is a git repository, with verification configured."""

    workspace: surfaces.Workspace
    repo: Path

    @property
    def records(self) -> Path:
        return self.workspace.root / ".devbench" / "verification-records"

    @property
    def comments(self) -> str:
        return self.workspace.unit_file.read_text(encoding="utf-8")

    def key_directories(self) -> list[Path]:
        return sorted(self.records.iterdir()) if self.records.is_dir() else []


def verification_section(
    *,
    enabled: bool,
    full: Sequence[str] | None,
    fast: Sequence[str] | None,
    timeout: int | None,
    key_files: Sequence[str] = (),
) -> str:
    """The ``verification`` section of a config file, in YAML flow style."""
    tiers: dict[str, Any] = {}
    for name, commands in (("fast", fast), ("full", full)):
        if commands is not None:
            tiers[name] = {"commands": list(commands), **({} if timeout is None else {"timeout_seconds": timeout})}
    section: dict[str, Any] = {"enabled": enabled, "tiers": tiers}
    if key_files:
        section["key_files"] = list(key_files)
    return "verification: " + json.dumps(section) + "\n"


@pytest.fixture
def make_workspace(tmp_path: Path, tmp_repo_dir: Path) -> Callable[..., VerificationWorkspace]:
    """Build a workspace around the test repository; ``section=False`` leaves the section out of the config."""

    def make(
        *,
        full: Sequence[str] | None = ("true",),
        fast: Sequence[str] | None = None,
        enabled: bool = True,
        timeout: int | None = 30,
        section: bool = True,
        key_files: Sequence[str] = (),
    ) -> VerificationWorkspace:
        extra = (
            verification_section(enabled=enabled, full=full, fast=fast, timeout=timeout, key_files=key_files)
            if section
            else ""
        )
        workspace = surfaces.build_workspace(tmp_path / "workspace", checkout_source=tmp_repo_dir, extra_config=extra)
        return VerificationWorkspace(workspace=workspace, repo=tmp_repo_dir)

    return make


@pytest.fixture
def run_cli(monkeypatch: pytest.MonkeyPatch) -> Callable[..., surfaces.CliResult]:
    """Run ``devbench <args>`` in this process against a workspace, as a subprocess would see it."""

    def run(prepared: VerificationWorkspace, *args: str) -> surfaces.CliResult:
        workspace = prepared.workspace
        monkeypatch.setattr("devbench.cli.RUNTIME_CONFIG", load_runtime_config(workspace.config_file, workspace.env))
        monkeypatch.setattr("devbench.cli.REPO_LOCAL_PATHS", {surfaces.REPO: workspace.checkout})
        monkeypatch.setattr("devbench.cli.WORKSPACE_ROOT", workspace.root)
        monkeypatch.setattr("devbench.cli.BACKLOG_ROOT", workspace.root / "backlog")
        monkeypatch.setattr("devbench.cli.BACKLOG_INDEX", workspace.root / "BACKLOG.md")
        monkeypatch.setattr("devbench.cli.resolve_repo", lambda name: name)
        monkeypatch.setattr("devbench.cli.validate_repo", lambda name: None)
        return surfaces.cli_in_process(args)

    return run
