"""Fixtures shared by the verification tests."""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from test_integration.conftest import git
from test_verification import surfaces
from test_verification.surfaces import CliResult

from devbench.config_loader import (
    RuntimeConfig,
    VerificationConfig,
    VerificationRepoConfig,
    VerificationTierConfig,
    get_effective_verification,
    load_runtime_config,
)
from devbench.constants import VERIFICATION_RECORDS_DIR_NAME, VERIFICATION_SELECT_TIMEOUT_DEFAULT_SECONDS
from devbench.verification.service import VerificationOutcome, VerificationRequest
from devbench.verification.store import RecordStore, StoredRecord

if TYPE_CHECKING:
    from devbench.verification.request import FastResolution

WAIT_SECONDS = 30
WAIT_LOOPS = 1500
BLOCKED_SECONDS = 5
FIRST_UNIT = surfaces.UNIT_ID
SECOND_UNIT = "EX-F1-S1-T2"
TAIL_HEADER = "--- log tail ---"
MARKER = re.compile(
    r"\[agent/orchestrator\] \[VERIFICATION_RUN\] key=(?P<key>[0-9a-f]{12}) tier=(?P<tier>\w+) result=(?P<result>\w+)"
    r" duration=(?P<duration>\d+\.\d)s cached=(?P<cached>true|false) waited=(?P<waited>\d+\.\d)s"
)
ARRIVAL_ENVIRONMENT_VARIABLE = "VERIFICATION_TEST_ARRIVED"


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


# The real command line tool, except that it creates a file when it reaches the lock, so a test can tell that it waits.
ANNOUNCE_THE_LOCK_THEN_RUN_THE_CLI = f"""
import os, sys
from pathlib import Path
from devbench import cli
from devbench.verification import service

take_the_lock = service.acquire_flock

def announce_then_take_the_lock(*args, **kwargs):
    Path(os.environ["{ARRIVAL_ENVIRONMENT_VARIABLE}"]).touch()
    return take_the_lock(*args, **kwargs)

service.acquire_flock = announce_then_take_the_lock
sys.argv = ["devbench", *sys.argv[1:]]
sys.exit(cli.main())
"""


def start_cli(prepared: VerificationWorkspace, *args: str, arrived: Path | None = None) -> subprocess.Popen[str]:
    """Start ``devbench <args>`` as a process; with ``arrived``, it creates that file when it reaches the lock."""
    env = dict(prepared.workspace.env)
    command = [sys.executable, "-m", "devbench", *args]
    if arrived is not None:
        env[ARRIVAL_ENVIRONMENT_VARIABLE] = str(arrived)
        command = [sys.executable, "-c", ANNOUNCE_THE_LOCK_THEN_RUN_THE_CLI, *args]
    return subprocess.Popen(
        command,
        env=env,
        cwd=prepared.workspace.root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


@contextlib.contextmanager
def running(*processes: subprocess.Popen[str]) -> Iterator[None]:
    """Make sure that no process this test started outlives it."""
    try:
        yield
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait()
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()


def wait_until_exists(path: Path) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(0.02)


def finish(process: subprocess.Popen[str]) -> tuple[int, str]:
    stdout, stderr = process.communicate(timeout=WAIT_SECONDS * 2)
    assert process.returncode is not None
    return process.returncode, stdout + stderr


def block_of(result: CliResult) -> dict[str, str]:
    """The ``key: value`` lines of the block, up to the log tail header; ``drift`` lines are joined by a comma."""
    fields: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if line == TAIL_HEADER:
            break
        name, _, value = line.partition(": ")
        fields[name] = f"{fields[name]},{value}" if name == "drift" and name in fields else value
    return fields


def tail_of(result: CliResult) -> list[str]:
    lines = result.stdout.splitlines()
    return lines[lines.index(TAIL_HEADER) + 1 :] if TAIL_HEADER in lines else []


def markers(prepared: VerificationWorkspace) -> list[re.Match[str]]:
    return [match for line in prepared.comments.splitlines() if (match := MARKER.search(line))]


def make_request(repo: Path, commands: Sequence[str], **changes: Any) -> VerificationRequest:
    fields: dict[str, Any] = {
        "repo": "org/repo",
        "tier": "full",
        "unit_id": FIRST_UNIT,
        "checkout_path": repo,
        "toplevel": repo,
        "owned_paths": (),
        "commands": tuple(commands),
        "key_files": (),
        "exclude": (),
        "timeout_seconds": WAIT_SECONDS,
        "no_cache": False,
    }
    return VerificationRequest(**{**fields, **changes})


class Arrivals:
    """Releases a latch file once ``expected`` callers have reached the lock, so that they really overlap."""

    def __init__(self, expected: int, release: Path) -> None:
        self._expected = expected
        self._release = release
        self._guard = threading.Lock()
        self._count = 0

    def wrap(
        self, real: Callable[..., contextlib.AbstractContextManager[None]]
    ) -> Callable[..., contextlib.AbstractContextManager[None]]:
        @contextlib.contextmanager
        def arriving(*args: Any, **kwargs: Any) -> Iterator[None]:
            with self._guard:
                self._count += 1
                if self._count == self._expected:
                    self._release.touch()
            with real(*args, **kwargs):
                yield

        return arriving


def run_in_threads[T](count: int, call: Callable[[], T]) -> list[T]:
    barrier = threading.Barrier(count)

    def start() -> T:
        barrier.wait(timeout=WAIT_SECONDS)
        return call()

    with ThreadPoolExecutor(max_workers=count) as pool:
        futures = [pool.submit(start) for _ in range(count)]
        return [future.result(timeout=WAIT_SECONDS * 2) for future in futures]


def unmerge_a_path(repo: Path) -> None:
    """Leave ``conflicted.txt`` unmerged in the index of ``repo``, as a conflicted merge does."""
    blobs = [
        subprocess.run(
            ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
            input=text,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        for text in ("base\n", "ours\n", "theirs\n")
    ]
    entries = "".join(f"100644 {blob} {stage}\tconflicted.txt\n" for stage, blob in enumerate(blobs, start=1))
    subprocess.run(["git", "-C", str(repo), "update-index", "--index-info"], input=entries, text=True, check=True)


def verification_section(
    *,
    enabled: bool,
    full: Sequence[str] | None,
    fast: Sequence[str] | None,
    timeout: int | None,
    key_files: Sequence[str] = (),
    repo_override: Mapping[str, Any] | None = None,
    select: str | None = None,
    select_timeout: int | None = None,
    escalate_paths: Sequence[str] = (),
) -> str:
    """The ``verification`` section of a config file, in YAML flow style; ``repo_override`` is the repo's own entry.

    ``select`` and ``select_timeout`` belong to the ``fast`` tier; ``escalate_paths`` is the project's list.
    """
    tiers: dict[str, Any] = {}
    for name, commands in (("fast", fast), ("full", full)):
        if commands is not None:
            tiers[name] = {"commands": list(commands), **({} if timeout is None else {"timeout_seconds": timeout})}
    if select is not None and "fast" in tiers:
        tiers["fast"]["select"] = select
    if select_timeout is not None and "fast" in tiers:
        tiers["fast"]["select_timeout_seconds"] = select_timeout
    section: dict[str, Any] = {"enabled": enabled, "tiers": tiers}
    if key_files:
        section["key_files"] = list(key_files)
    if escalate_paths:
        section["escalate_paths"] = list(escalate_paths)
    if repo_override is not None:
        section["repos"] = {surfaces.REPO: dict(repo_override)}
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
        repo_override: Mapping[str, Any] | None = None,
        select: str | None = None,
        select_timeout: int | None = None,
        escalate_paths: Sequence[str] = (),
    ) -> VerificationWorkspace:
        extra = (
            verification_section(
                enabled=enabled,
                full=full,
                fast=fast,
                timeout=timeout,
                key_files=key_files,
                repo_override=repo_override,
                select=select,
                select_timeout=select_timeout,
                escalate_paths=escalate_paths,
            )
            if section
            else ""
        )
        workspace = surfaces.build_workspace(tmp_path / "workspace", checkout_source=tmp_repo_dir, extra_config=extra)
        return VerificationWorkspace(workspace=workspace, repo=tmp_repo_dir)

    return make


@pytest.fixture
def bind_cli(monkeypatch: pytest.MonkeyPatch) -> Callable[[VerificationWorkspace], None]:
    """Point the command line tool of this process at a workspace, as a subprocess started in it would be."""

    def bind(prepared: VerificationWorkspace) -> None:
        workspace = prepared.workspace
        monkeypatch.setattr("devbench.cli.RUNTIME_CONFIG", load_runtime_config(workspace.config_file, workspace.env))
        monkeypatch.setattr("devbench.cli.REPO_LOCAL_PATHS", {surfaces.REPO: workspace.checkout})
        monkeypatch.setattr("devbench.cli.WORKSPACE_ROOT", workspace.root)
        monkeypatch.setattr("devbench.cli.BACKLOG_ROOT", workspace.root / "backlog")
        monkeypatch.setattr("devbench.cli.BACKLOG_INDEX", workspace.root / "BACKLOG.md")
        monkeypatch.setattr("devbench.cli.resolve_repo", lambda name: name)
        monkeypatch.setattr("devbench.cli.validate_repo", lambda name: None)

    return bind


@pytest.fixture
def run_cli(bind_cli: Callable[[VerificationWorkspace], None]) -> Callable[..., surfaces.CliResult]:
    """Run ``devbench <args>`` in this process against a workspace, as a subprocess would see it."""

    def run(prepared: VerificationWorkspace, *args: str) -> surfaces.CliResult:
        bind_cli(prepared)
        return surfaces.cli_in_process(args)

    return run


def snapshot(root: Path, *, skip: str | None = None) -> dict[str, str]:
    """Every file under ``root`` by relative path, with a digest of its bytes, but none under the directory ``skip``."""
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file() and (skip is None or skip not in path.relative_to(root).parts)
    }


COMMIT_CHECK_TIMEOUT_SECONDS = 30
# The three ways verification is off for the sample repository, as arguments of ``commit_check_config``: no section,
# a section that is disabled although it declares tiers, and a project that is enabled with the repository switched off.
OFF_CONFIGURATIONS: dict[str, dict[str, Any]] = {
    "no-section": {"section": False},
    "disabled-with-tiers": {"enabled": False},
    "repo-override-off": {"repo_override": VerificationRepoConfig(enabled=False)},
}


def commit_check_config(
    *,
    commands: Sequence[str] | None = ("true",),
    enabled: bool = True,
    timeout: int | None = COMMIT_CHECK_TIMEOUT_SECONDS,
    key_files: Sequence[str] = (),
    exclude: Sequence[str] = (),
    repo_override: VerificationRepoConfig | None = None,
    repos: Mapping[str, VerificationRepoConfig] | None = None,
    section: bool = True,
    fast: Sequence[str] | None = None,
    select: str | None = None,
    select_timeout: int = VERIFICATION_SELECT_TIMEOUT_DEFAULT_SECONDS,
    escalate_paths: Sequence[str] = (),
) -> RuntimeConfig:
    """A runtime configuration whose ``full`` tier runs ``commands``.

    ``None`` declares no tier and ``section=False`` no section. ``fast`` declares a ``fast`` tier of those commands,
    with the selector ``select`` and its time bound ``select_timeout``; ``escalate_paths`` is the project's list.

    ``repo_override`` is the entry of the sample repository ``surfaces.REPO``; ``repos`` holds entries by name.
    """
    tiers = {} if commands is None else {"full": VerificationTierConfig(tuple(commands), timeout)}
    if fast is not None:
        tiers["fast"] = VerificationTierConfig(tuple(fast), timeout, select, select_timeout)
    overrides = {**({} if repo_override is None else {surfaces.REPO: repo_override}), **(repos or {})}
    verification = VerificationConfig(
        enabled=enabled,
        tiers=tiers,
        key_files=tuple(key_files),
        exclude=tuple(exclude),
        repos=overrides,
        escalate_paths=tuple(escalate_paths),
    )
    return dataclasses.replace(RuntimeConfig(), verification=verification if section else VerificationConfig())


@dataclass(frozen=True)
class CommitCheck:
    """A repository to commit in, a workspace beside it that holds the records, and the configuration of the check."""

    repo: Path
    workspace: Path
    config: RuntimeConfig
    name: str = surfaces.REPO

    def settings(self, **changes: Any) -> CommitCheck:
        """The same repository and workspace under another configuration (see :func:`commit_check_config`)."""
        return dataclasses.replace(self, config=commit_check_config(**changes))

    def call(self) -> None:
        """Run the check as ``GitOpsService`` runs it, with this configuration and workspace."""
        from devbench.verification.commit_check import require_verified_tree

        require_verified_tree(self.name, self.repo, **self.names())

    def names(self) -> dict[str, Any]:
        return {
            "runtime_config": self.config,
            "workspace_root": self.workspace,
            "backlog_root": self.workspace / "backlog",
            "backlog_index": self.workspace / "BACKLOG.md",
            "log_file": lambda: self.workspace / "orchestrator.log",
            "default_timeout_seconds": COMMIT_CHECK_TIMEOUT_SECONDS,
        }

    def request(self, unit_id: str = FIRST_UNIT) -> VerificationRequest:
        """The request a consumer of unit ``unit_id`` makes for this repository's ``full`` tier."""
        from devbench.verification.request import build_request

        request = build_request(unit_id, self.name, self.repo, tier="full", no_cache=False, **self.names())
        assert isinstance(request, VerificationRequest)
        return request

    def fast_request(self, unit_id: str = FIRST_UNIT, *, no_cache: bool = False) -> VerificationRequest:
        """The request a consumer of unit ``unit_id`` makes for this repository's ``fast`` tier, unresolved."""
        from devbench.verification.request import build_request

        request = build_request(unit_id, self.name, self.repo, tier="fast", no_cache=no_cache, **self.names())
        assert isinstance(request, VerificationRequest)
        return request

    def resolve(
        self,
        *,
        task_type: str | None = None,
        production_rows: bool = True,
        unit_id: str = FIRST_UNIT,
        no_cache: bool = False,
    ) -> FastResolution:
        """What a request for the ``fast`` tier of this repository is answered with, as the commands resolve it."""
        from devbench.verification.request import build_request, resolve_fast_request

        names = self.names()
        resolution = resolve_fast_request(
            self.fast_request(unit_id, no_cache=no_cache),
            settings=get_effective_verification(self.name, self.config),
            task_type=task_type,
            production_rows=production_rows,
            build_full=lambda: build_request(unit_id, self.name, self.repo, tier="full", no_cache=no_cache, **names),
        )
        assert not isinstance(resolution, str)
        return resolution

    def serve(self, resolution: FastResolution) -> VerificationOutcome:
        """The record that answers a resolved request, run when nobody has run it, as the commands get it."""
        from devbench.verification.service import ensure_record

        return ensure_record(resolution.request, self.store(), state=resolution.state)

    def store(self) -> RecordStore:
        return RecordStore(self.workspace / VERIFICATION_RECORDS_DIR_NAME)

    def record_as_another_consumer(self, unit_id: str = FIRST_UNIT) -> StoredRecord:
        """Make the record of the current state the way ``run-tests`` of another unit does."""
        from devbench.verification.service import ensure_record

        outcome = ensure_record(self.request(unit_id), self.store())
        assert outcome.stored is not None
        return outcome.stored

    def key_directories(self) -> list[Path]:
        records = self.workspace / VERIFICATION_RECORDS_DIR_NAME
        return sorted(records.iterdir()) if records.is_dir() else []

    def results(self) -> list[str]:
        """The result of every record of every key, in key and attempt order."""
        store = self.store()
        return [stored.record.result for key in self.key_directories() for stored in store.read_all(key.name)]


@pytest.fixture
def make_check(tmp_path: Path, tmp_repo_dir: Path) -> Callable[..., CommitCheck]:
    """Build a :class:`CommitCheck` around the test repository; the keyword arguments are those of the configuration."""

    def make(**config: Any) -> CommitCheck:
        return CommitCheck(tmp_repo_dir, tmp_path / "workspace", commit_check_config(**config))

    return make


def stage(repo: Path, relpath: str, text: str) -> None:
    """Write ``relpath`` in ``repo`` and stage it."""
    path = repo / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    git(repo, "add", relpath)
