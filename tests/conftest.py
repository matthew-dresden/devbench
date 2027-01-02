"""Shared pytest fixtures for the devbench test suite."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

# ---------------------------------------------------------------------------
# Workspace isolation (issue #292).
#
# These were previously ``os.environ.setdefault``, which meant the suite
# INHERITED whatever the ambient shell already had. devbench is developed with
# devbench, so the executor runs the suite from inside a live workspace with
# DEVBENCH_WORKSPACE_ROOT and DEVBENCH_LOG_FILE exported. Tests therefore
# resolved live paths and wrote to them: fixture work-unit state landed in the
# real ``.devbench/ci-failures/`` and ``.devbench/pr-bot-feedback/``, and
# fabricated lifecycle records -- [ORCHESTRATOR_TERMINAL_EXIT], [QUOTA_WAITING],
# [ORCHESTRATOR_AUTO_RESTART], "Merged PR #42" -- were appended to the live
# orchestrator log for events that never happened. Those are the exact markers
# the reporting layer parses, so a test run could drive an operator's status
# and report output.
#
# Assignment is now unconditional. An ambient value is not a configuration the
# suite may honour; it is the hazard. The root is a fresh per-run temporary
# directory rather than a fixed path so concurrent runs cannot collide and no
# run can be steered onto a real workspace.
# ---------------------------------------------------------------------------
os.environ["DEVBENCH_CLAUDE_MODEL"] = "test-model"
os.environ["DEVBENCH_WORKSPACE_ROOT"] = tempfile.mkdtemp(prefix="devbench-test-workspace-")
os.environ["DEVBENCH_PROJECT_ROOT"] = os.environ["DEVBENCH_WORKSPACE_ROOT"]
os.environ["DEVBENCH_LOG_FILE"] = str(Path(os.environ["DEVBENCH_WORKSPACE_ROOT"]) / "orchestrator.log")
# Point to the test fixture YAML config so config.py can resolve ALLOWED_REPOS
# from the YAML repos section (the only supported source). Also forced: an
# inherited config path would reintroduce the operator's real repo list.
os.environ["DEVBENCH_CONFIG_PATH"] = str(Path(__file__).parent / "fixtures" / "test_devbench.yaml")
# A session name makes log_setup resolve a per-session directory under the
# workspace root; leaving an inherited one in place would send session logs to
# the live workspace's session tree.
os.environ.pop("DEVBENCH_SESSION_NAME", None)
# The LLM-backend toggle must come from the fixture YAML, never from the shell
# (issue #342). An operator running Bedrock exports DEVBENCH_USE_BEDROCK=1 for
# their real workspace, and env beats yaml, so an inherited value silently
# flipped `use_bedrock` for the whole suite: every test asserting the Anthropic
# path (short names, `claude-*` ids, the "not a valid Anthropic API" rejection)
# failed with a Bedrock complaint, and the suite became unrunnable in exactly
# the shell where devbench is configured. Popped rather than pinned to a value
# so the fixture YAML stays the single source of truth; the tests that exercise
# either backend set it explicitly per-case.
os.environ.pop("DEVBENCH_USE_BEDROCK", None)
os.environ.pop("DEVBENCH_BEDROCK_REGION", None)

import pytest
from fixtures.data import WORK_UNIT_MARKDOWN_TEMPLATE as _WORK_UNIT_TEMPLATE
from git_identity import ensure_identity

from devbench import secret_scan
from devbench.backlog.work_unit import WorkUnit, WorkUnitStatus, WorkUnitType

# The suite plugin: --shard, --shuffle-seed, --time-budget and --record-durations (tests/suite_support.py).
# This module does not import it: pytest has to be first to import a plugin, or it cannot rewrite its asserts.
pytest_plugins = ["suite_support"]

_WORKSPACE_ROOT = os.environ.get("DEVBENCH_WORKSPACE_ROOT", "/tmp/test-workspace")

# Push-broker isolation (see ``_isolate_push_broker``). The dummy matches the placeholder the integration
# conftest passes its subprocesses; it is deliberately not shaped like a real GitHub token.
_DUMMY_GH_TOKEN = "dummy-token"
_BROKER_ENV_PREFIX = "DEVBENCH_BROKER_"
_PUSH_BROKER_STATE_ROOT = "/tmp"
_PUSH_BROKER_STATE_PREFIX = "dvb-"
_ABSENT_TOKEN_FILE_NAME = "absent-gh-token"


@pytest.fixture(scope="session", autouse=True)
def _discard_template_repositories() -> Iterator[None]:
    """Remove the template repositories this process built, when its session ends."""
    import suite_support

    yield
    suite_support.TEMPLATES.discard()


@pytest.fixture(autouse=True)
def _neutralise_transport_restart_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never spend real wall-clock time on SDK transport-restart backoff.

    ``cli._sleep_between_transport_restarts`` paces the orchestrator's restarts
    after an SDK transport error, doubling up to a ceiling. That pacing is
    correct in production and ruinous in a test: any test driving the restart
    loop to its cap sleeps for minutes. When the backoff was first added, two
    such classes existed and the suite went from roughly six minutes to eleven.

    Neutralised here, unconditionally and suite-wide, rather than per class.
    Per-class opt-out is a list a future test can silently fail to join, and
    that failure mode is not a red test -- it is a suite that quietly gets
    slower, which nobody bisects. Same reasoning as the workspace isolation
    above: not a configuration each test may honour, a hazard the suite closes
    once.

    Tests that assert the pacing itself (``TestTransportRestartBackoffSeconds``
    for the arithmetic, ``test_loop_applies_exponential_backoff_between_restarts``
    for the loop) re-patch this same seam with a recorder. A later
    ``monkeypatch.setattr`` wins over this one, so those keep full coverage of
    the delays without waiting for them.

    Targeted by dotted path so importing ``devbench.cli`` stays lazy -- most of
    the suite never touches the restart loop.
    """
    monkeypatch.setattr("devbench.cli._sleep_between_transport_restarts", lambda seconds: None)


@pytest.fixture(autouse=True)
def _neutralise_start_token_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never let ``devbench start`` ask GitHub whether the token can push during a unit test.

    ``cli._start_preflight_errors`` reads ``permissions.push`` for every repo in
    ``RUNTIME_CONFIG.repos`` through ``gh api`` (P-56). The in-process ``cmd_start`` tests run against
    the suite's real configured repos, so without this seam each of them would make a live GitHub call
    and fail on whatever credentials the host happens to hold. Nothing in those tests is about the
    token; the tests that are (``TestCmdStartPushPermissionPreflight``) override this fixture by name
    and patch the ``gh`` boundary themselves, and the subprocess tests run against a fake ``gh``.

    Neutralised suite-wide for the same reason as the backoff above: an opt-out list is one a future
    ``cmd_start`` test can silently fail to join, and the failure is a flaky network call, not a red test.

    Targeted by dotted path so importing ``devbench.cli`` stays lazy.

    ``raising=False`` is deliberate and narrow. ``_token_push_errors`` is introduced by the same change
    as this fixture, and the TDD RED gate re-runs a named test with that change's production source
    stashed back to its pre-change form. A strict ``setattr`` would fail this autouse fixture during
    setup for every test in the file, so the named test would report ERROR instead of the assertion
    FAILED the gate requires. Missing-seam protection is not given up: ``TestStartTokenPreflightNeutraliser``
    in ``tests/test_cli.py`` fails if ``_start_preflight_errors`` ever stops going through the patched
    name, which a rename of the seam would cause.
    """
    monkeypatch.setattr("devbench.cli._token_push_errors", lambda repo_names: [], raising=False)


def _neutral_agent_sandbox_run(broker: object, run_root: Path) -> object:
    """Stand in for ``cli._prepare_agent_sandbox``: empty settings, and the run directory ``start`` already made."""
    from devbench import cli

    return cli._AgentSandboxRun(settings="{}", run_root=run_root)


@pytest.fixture(autouse=True)
def _neutralise_agent_sandbox_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never let an in-process ``check`` or ``start`` test try the real sandbox or scan the machine's credentials.

    ``cli._sandbox_preflight_errors`` runs ``bwrap`` and looks for ``socat`` on Linux, ``cli._credential_sweep_errors``
    scans the workspace, the checkouts, the home directory and the environment with the real scanner, and
    ``cli._prepare_agent_sandbox`` builds the policy from the configured repositories and the state home. The in-process
    ``cmd_check`` and ``cmd_start`` tests run on whatever machine the suite is on, against configurations that are often
    partial stand-ins, so without this seam each of them would depend on that machine's sandbox support, on what its
    home directory holds and on a complete configuration. The tests that are about the preflight, the sweep and the
    policy override this fixture by name (or call the real functions in ``devbench.agent_sandbox`` and
    ``devbench.secret_scan`` directly), and the subprocess tests of ``check`` and ``start`` run the real code against a
    curated ``PATH``.

    This is a test fixture only: no environment variable, key or flag of the product skips the preflight, the sweep
    or the policy.

    Targeted by dotted path so importing ``devbench.cli`` stays lazy, with ``raising=False`` for the reason the token
    preflight fixture above gives. ``TestAgentSandboxPreflightNeutraliser`` in ``tests/test_cli.py`` fails if
    ``cmd_check``, ``_start_preflight_errors`` or ``cmd_start`` stops going through the patched names, and
    ``tests/test_workspace_isolation.py`` pins the fixture itself.
    """
    monkeypatch.setattr("devbench.cli._sandbox_preflight_errors", list, raising=False)
    monkeypatch.setattr("devbench.cli._credential_sweep_errors", lambda config: [], raising=False)
    monkeypatch.setattr("devbench.cli._prepare_agent_sandbox", _neutral_agent_sandbox_run, raising=False)


def _neutral_docker_proxy(session_name: str, run_root: Path, stack: object) -> None:
    """Stand in for ``cli._start_docker_proxy``: no daemon is looked for, no proxy starts and no probe runs."""


def _neutral_socket_proof(sandbox_run: object) -> None:
    """Stand in for ``cli._prove_sockets_hidden``: the proof reports that the sockets are hidden."""


@pytest.fixture(autouse=True)
def _neutralise_docker_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never let an in-process ``start`` test look for a Docker daemon, start a proxy or run the startup probe.

    ``cli._start_docker_proxy`` looks for the daemon sockets of the machine, binds a socket in the state directory and,
    when a daemon answers, runs containers and a build through it. The in-process ``cmd_start`` tests run on whatever
    machine the suite is on, so without this seam each of them would depend on that machine's Docker. The tests that are
    about the proxy override this fixture by name and patch the daemon boundary themselves.

    This is a test fixture only: no environment variable, key or flag of the product skips the proxy or the probe.

    Targeted by dotted path so importing ``devbench.cli`` stays lazy, with ``raising=False`` for the reason the token
    preflight fixture above gives. ``TestDockerProxyAndSocketProofNeutralisers`` in ``tests/test_cli.py`` fails if
    ``cmd_start`` stops going through the patched name, and ``tests/test_workspace_isolation.py`` pins the fixture
    itself.
    """
    monkeypatch.setattr("devbench.cli._start_docker_proxy", _neutral_docker_proxy, raising=False)


@pytest.fixture(autouse=True)
def _neutralise_socket_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never let an in-process ``start`` test locate the sandbox runtime or run the canary.

    ``cli._prove_sockets_hidden`` starts the pinned sandbox runtime and makes sockets in the directories that the
    sandbox hides. The tests that are about the proof override this fixture by name and script the runtime and the
    canary themselves; the subprocess tests of ``start`` replace the function in the child.

    This is a test fixture only: no environment variable, key or flag of the product skips the proof.

    Targeted by dotted path with ``raising=False`` as above; ``TestDockerProxyAndSocketProofNeutralisers`` and
    ``tests/test_workspace_isolation.py`` pin it.
    """
    monkeypatch.setattr("devbench.cli._prove_sockets_hidden", _neutral_socket_proof, raising=False)


@pytest.fixture(autouse=True)
def _neutralise_checkpoint_mirroring(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never let an in-process test mirror a checkpoint ref: the key defaults to on, and a mirror reaches the broker.

    ``cli._mirror_checkpoints_best_effort`` reads ``devbench.config.PUSH_CHECKPOINTS`` each time it runs. With the key
    on, the real-git claim tests and the stop-handler tests would each ask a push broker to fetch from the
    repository's configured remote, which is a live network call from a unit test. A test that needs the mirror
    patches the same name to ``True`` by name and fakes the client or the primitive itself.

    The subprocess integration tests run the real configuration and a hosted broker, so an in-process patch does not
    reach them: they set the key through the seeded workspace (``git_ops_extra``) when they need it off.

    This is a test fixture only: no environment variable, key or flag of the product skips the mirror.

    Targeted by dotted path so importing ``devbench.config`` stays lazy, with ``raising=False`` for the reason the
    token preflight fixture above gives. ``TestTheCheckpointMirrorSeam`` in ``tests/test_cli.py`` fails if the wrapper
    stops reading the patched name, and ``TestConftestNeutralisesCheckpointMirroring`` in
    ``tests/test_workspace_isolation.py`` pins the fixture itself.
    """
    monkeypatch.setattr("devbench.config.PUSH_CHECKPOINTS", False, raising=False)


@pytest.fixture(autouse=True)
def _isolate_push_broker(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Give every test a private push-broker state directory and a dummy GitHub token.

    Spec 2 Section 4.15 has ``devbench start`` host a push broker that keeps a socket and staging
    repositories under ``$XDG_STATE_HOME`` and reads a GitHub token. A ``cmd_start`` test running it would
    therefore write under the developer's home and read the developer's real token (spec 2 Section 10.2
    rule 1). This fixture closes that hazard in advance and imports nothing the broker adds, so it holds
    both before and after the broker lands. Per test, this fixture:

    * points ``XDG_STATE_HOME`` at a fresh ``tempfile.mkdtemp`` directory directly under ``/tmp`` and
      removes it at teardown. The directory is short on purpose: a Unix socket path is limited to about
      a hundred bytes, which rules out pytest's long temporary paths;
    * sets ``GH_TOKEN`` to a dummy and points ``devbench.config.GH_TOKEN_FILE`` at a path inside that
      directory that does not exist, because ``get_gh_token`` reads the file before the environment;
    * deletes every ``DEVBENCH_BROKER_*`` variable. Matched by prefix, so no constant is imported from
      ``devbench.constants`` and a broker variable added later is covered without editing this fixture.

    Every value is assigned, never inherited, and the fixture is suite-wide rather than opt-in, for the
    same reasons as the workspace isolation and the fixtures above: an ambient value is the hazard, not
    a configuration the suite may honour, and an opt-in list is one a future ``cmd_start`` test can
    silently fail to join. That failure would be a broker writing to the real home directory, not a red
    test.

    ``tests/test_workspace_isolation.py`` pins all of this, including the override of hostile ambient
    values and the removal of the directory.
    """
    state_dir = Path(tempfile.mkdtemp(prefix=_PUSH_BROKER_STATE_PREFIX, dir=_PUSH_BROKER_STATE_ROOT))
    try:
        monkeypatch.setenv("XDG_STATE_HOME", str(state_dir))
        monkeypatch.setenv("GH_TOKEN", _DUMMY_GH_TOKEN)
        monkeypatch.setattr("devbench.config.GH_TOKEN_FILE", state_dir / _ABSENT_TOKEN_FILE_NAME)
        ambient_broker_vars = [var for var in os.environ if var.startswith(_BROKER_ENV_PREFIX)]
        for var in ambient_broker_vars:
            monkeypatch.delenv(var)
        yield
    finally:
        shutil.rmtree(state_dir)


@pytest.fixture
def tmp_work_unit_file(tmp_path: Path) -> Path:
    """Create a temporary .md file with valid work-unit format."""
    content = _WORK_UNIT_TEMPLATE.format(
        unit_id="E0-F1-S1-T1",
        title="Create Test Makefile",
        status="in-queue",
        description="Create the Makefile structure for the test repository.",
        repo="example-org/git-repo",
        repo_short="git-repo",
        unit_id_lower="e0-f1-s1-t1",
        dep_rows="| E0-F1-S1 | git-repo Makefile and Targets | Done |",
        workspace_root=_WORKSPACE_ROOT,
    )
    file_path = tmp_path / "E0-F1-S1-T1.md"
    file_path.write_text(content)
    return file_path


def _build_repository_template(repo_dir: Path) -> None:
    """Make the repository that every ``tmp_repo_dir`` is a copy of: the one place its commit is made."""
    subprocess.run(
        ["git", "init"],
        cwd=repo_dir,
        capture_output=True,
        check=True,
    )
    ensure_identity(repo_dir)
    # Create initial commit
    readme = repo_dir / "README.md"
    readme.write_text("# Test Repo\n")
    subprocess.run(
        ["git", "add", "-A"],
        cwd=repo_dir,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "Initial commit"],
        cwd=repo_dir,
        capture_output=True,
        check=True,
    )
    # Ensure branch is called "main" regardless of system git defaults
    subprocess.run(
        ["git", "branch", "-M", "main"],
        cwd=repo_dir,
        capture_output=True,
        check=True,
    )
    # Set up origin so _get_default_branch() works: point origin at self,
    # fetch to create origin/main, then write origin/HEAD symref.
    subprocess.run(
        ["git", "remote", "add", "origin", repo_dir.as_posix()],
        cwd=repo_dir,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "fetch", "origin"],
        cwd=repo_dir,
        capture_output=True,
        check=True,
    )
    head_ref = repo_dir / ".git" / "refs" / "remotes" / "origin" / "HEAD"
    head_ref.write_text("ref: refs/remotes/origin/main\n")


@pytest.fixture
def tmp_repo_dir(tmp_path: Path) -> Path:
    """Create a temporary directory with an initialised git repository.

    A plain copy of a template that each xdist worker builds once, with ``origin`` pointed at the copy and the
    identity probed. A copy runs no init, add, commit, fetch, branch, tag or push, and no commit hook is switched
    off: the template's one commit runs them all (docs/testing.md).
    """
    import suite_support

    repo_dir = tmp_path / "repo"
    template = suite_support.TEMPLATES.get("repository", _build_repository_template)
    return suite_support.copy_repository_template(template, repo_dir, origin=repo_dir)


@pytest.fixture
def mock_backlog_index(tmp_path: Path) -> Path:
    """Create a temporary BACKLOG.md with sample table rows and matching work-unit files."""
    content = """\
# Backlog

## Full Work Unit Index

### E0: Repository Development Tooling Setup

| ID | Title | Type | Status | Dependencies | Repo | File Path |
|-----|-------|------|--------|-------------|------|-----------|
| E0-F1-S1-T1 | Create Makefile | Task | in-queue | None | git-repo | `backlog/E0-F1-S1-T1.md` |
| E0-F1-S1-T2 | Lint Targets | Task | in-queue | E0-F1-S1-T1 | git-repo | `backlog/E0-F1-S1-T2.md` |
| E0-F1-S1-T3 | Test Targets | Task | done | None | git-repo | `backlog/E0-F1-S1-T3.md` |
| E0-F1-S1 | Story One | Story | in-queue | None | git-repo | `backlog/E0-F1-S1.md` |
| E0-F1 | Feature One | Feature | in-queue | None | git-repo | `backlog/E0-F1.md` |
"""
    index_path = tmp_path / "BACKLOG.md"
    index_path.write_text(content)

    # Create the work-unit files referenced by the index so parse_index can
    # delegate to parse_work_unit_file for each row.
    backlog_dir = tmp_path / "backlog"
    backlog_dir.mkdir(exist_ok=True)
    _work_units = [
        ("E0-F1-S1-T1", "Create Makefile", "in-queue", "Task"),
        ("E0-F1-S1-T2", "Lint Targets", "in-queue", "Task"),
        ("E0-F1-S1-T3", "Test Targets", "done", "Task"),
        ("E0-F1-S1", "Story One", "in-queue", "Story"),
        ("E0-F1", "Feature One", "in-queue", "Feature"),
    ]
    for unit_id, title, status, _ in _work_units:
        (backlog_dir / f"{unit_id}.md").write_text(f"# {unit_id}: {title}\n\n## Status: {status}\n")

    return index_path


@pytest.fixture
def sample_work_unit(tmp_path: Path) -> WorkUnit:
    """Return a WorkUnit dataclass instance with test data, backed by a real file."""
    file_path = tmp_path / "E0-F1-S1-T1.md"
    file_path.write_text(
        _WORK_UNIT_TEMPLATE.format(
            unit_id="E0-F1-S1-T1",
            title="Create Test Makefile",
            status="in-queue",
            description="Sample description.",
            repo="example-org/git-repo",
            repo_short="git-repo",
            unit_id_lower="e0-f1-s1-t1",
            dep_rows="| E0-F1-S1 | Story One | Done |",
            workspace_root=_WORKSPACE_ROOT,
        )
    )
    return WorkUnit(
        id="E0-F1-S1-T1",
        title="Create Test Makefile",
        status=WorkUnitStatus.IN_QUEUE,
        unit_type=WorkUnitType.TASK,
        file_path=file_path,
        repo="example-org/git-repo",
        dependencies=["E0-F1-S1"],
        acceptance_criteria=["AC-FUNC-001", "AC-TEST-001"],
        description="Sample description.",
    )


@pytest.fixture
def backlog_dir(tmp_path: Path) -> Path:
    """Create and return the backlog subdirectory under tmp_path."""
    from devbench.constants import BACKLOG_SUBDIR

    d = tmp_path / BACKLOG_SUBDIR
    d.mkdir()
    return d


@pytest.fixture
def fresh_config(monkeypatch: pytest.MonkeyPatch) -> Iterator[ModuleType]:
    """Yield a freshly-imported ``devbench.config`` module under monkeypatched env.

    TD-10: collapses the ad-hoc ``importlib.reload(config)`` pattern in
    ``tests/test_config.py``. Each test that wants a fresh config calls
    this fixture, applies whatever env-var overrides via the supplied
    ``monkeypatch``, and gets a re-imported config module that picks
    up the new env values. On teardown the module is reloaded once
    more under the test runner's normal env so subsequent tests see
    the baseline state.
    """
    import importlib

    from devbench import config as _config

    importlib.reload(_config)
    try:
        yield _config
    finally:
        importlib.reload(_config)


# ---------------------------------------------------------------------------
# TD-8: every collected test gets a marker.
#
# The pyproject's ``[tool.pytest.ini_options].markers`` registry defines
# ``unit`` and ``functional``. Files under ``tests/test_integration/``
# default to ``functional``; everything else defaults to ``unit``. Tests
# that already declare a marker explicitly (via ``@pytest.mark.<name>``
# at function/class level OR ``pytestmark`` at module level) keep that
# marker -- the hook is purely additive.
# ---------------------------------------------------------------------------


@pytest.fixture
def verified_scanner(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Stand in for ``secret_scan.verify_scanner`` so a broker can start without the real gitleaks.

    Returns the stub: its ``return_value`` is the path the broker records as the scanner it verified, and a test
    sets ``side_effect`` to make the verification fail.
    """
    stub = MagicMock(return_value=Path("/verified/gitleaks"))
    monkeypatch.setattr(secret_scan, "verify_scanner", stub)
    return stub


def pytest_configure(config: pytest.Config) -> None:
    """Ensure the test workspace contains a minimal BACKLOG.md at session start.

    CLI functions that call BacklogParser(backlog_index=BACKLOG_INDEX).parse_index()
    -- where BACKLOG_INDEX resolves relative to DEVBENCH_WORKSPACE_ROOT -- raise
    FileNotFoundError when the file is absent and the test does not patch
    BACKLOG_INDEX itself.  Creating a stub BACKLOG.md here prevents those
    failures without altering any test fixture or production code.

    The stub uses a non-conflicting ID (E0-F0-S0-T0) so it cannot be resolved
    by _resolve_unit_file() for tests that use IDs like E0-F1-S1-T1.
    """
    workspace = Path(os.environ.get("DEVBENCH_WORKSPACE_ROOT", "/tmp/test-workspace"))
    workspace.mkdir(parents=True, exist_ok=True)
    backlog_index = workspace / "BACKLOG.md"
    if backlog_index.exists():
        return
    stub_dir = workspace / "backlog" / "E0-stub"
    stub_dir.mkdir(parents=True, exist_ok=True)
    (stub_dir / "E0-F0-S0-T0.md").write_text(
        "# E0-F0-S0-T0: Stub\n\n## Status: done\n\n## Changes Manifest\n\n| File | Change |\n|------|--------|\n"
    )
    backlog_index.write_text(
        "# Backlog\n\n"
        "## Full Work Unit Index\n\n"
        "### E0: Test\n\n"
        "| ID | Title | Type | Status | Dependencies | Repo | File Path |\n"
        "|-----|-------|------|--------|-------------|------|----------|\n"
        "| E0-F0-S0-T0 | Stub | Task | done | None | test-repo |"
        " `backlog/E0-stub/E0-F0-S0-T0.md` |\n"
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Apply default ``unit`` / ``functional`` markers based on path."""
    for item in items:
        existing = {mark.name for mark in item.iter_markers()}
        if "unit" in existing or "functional" in existing:
            continue
        location = str(getattr(item, "fspath", "")) or str(item.nodeid)
        if "/test_integration/" in location:
            item.add_marker(pytest.mark.functional)
        else:
            item.add_marker(pytest.mark.unit)
