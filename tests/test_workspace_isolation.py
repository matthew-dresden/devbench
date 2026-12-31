"""Regression tests for test-suite workspace isolation (issue #292).

devbench is developed with devbench, so the executor runs this suite from
inside a live workspace with ``DEVBENCH_WORKSPACE_ROOT`` and
``DEVBENCH_LOG_FILE`` exported. ``conftest.py`` previously used
``os.environ.setdefault`` for both, which means it INHERITED those values and
tests resolved live paths.

The observed damage: fixture work-unit state written into the real
``.devbench/ci-failures/`` and ``.devbench/pr-bot-feedback/`` under IDs that
exist only in ``tests/``, and fabricated lifecycle records appended to the
live orchestrator log -- ``[ORCHESTRATOR_TERMINAL_EXIT]``,
``[QUOTA_WAITING]``, ``[ORCHESTRATOR_AUTO_RESTART]``, ``Merged PR #42`` --
for events that never occurred. Those are precisely the markers the reporting
layer parses, so a test run could drive an operator's status and report
output.

These tests pin the isolation itself, not a symptom of it.

The push broker is covered the same way (spec 2 Section 10.2 rule 1). Spec 2 Section 4.15 has
``devbench start`` host a push broker that keeps a socket and staging repositories under
``$XDG_STATE_HOME`` and reads a GitHub token, so a ``cmd_start`` test running it would write under the
real home and read the real token. ``TestConftestIsolatesPushBrokerState`` pins the per-test directory, the
dummy token, the absent token file and the cleared ``DEVBENCH_BROKER_*`` variables;
``TestAmbientPushBrokerStateCannotSteerTheSuite`` and ``TestPushBrokerStateDirectoryLifecycle``
re-run that class in a child pytest to prove the override and the cleanup.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from suite_support import scrubbed_child_env

from devbench import config

_ISOLATION_VARS = ("DEVBENCH_WORKSPACE_ROOT", "DEVBENCH_PROJECT_ROOT", "DEVBENCH_LOG_FILE")

# The contract the push-broker fixture in conftest.py must keep. They are pinned here rather than
# imported from conftest: a test that read the fixture's own constants could never disagree with it.
_STATE_DIR_ROOT = Path("/tmp")
# A Unix socket path is limited to about a hundred bytes and spec 2 Section 4.15 puts the broker's socket
# under this directory, which rules out pytest's long temporary paths.
_STATE_DIR_MAX_LENGTH = 40
_DUMMY_GH_TOKEN = "dummy-token"
_BROKER_ENV_PREFIX = "DEVBENCH_BROKER_"
_PUSH_BROKER_CLASS = "TestConftestIsolatesPushBrokerState"

# Pytest imports every test module during collection, which finishes before any fixture runs, so this
# is the value the shell exported and not the one the push-broker fixture then installs.
_AMBIENT_XDG_STATE_HOME = os.environ.get("XDG_STATE_HOME")

# A child-pytest plugin that records the state directory each test sees once every fixture is set up.
# It lets the parent check, after the child exits, that each directory is gone and none was reused.
_STATE_DIR_RECORDER = """\
import os
from pathlib import Path


def pytest_runtest_call(item):
    with Path({record!r}).open("a", encoding="utf-8") as handle:
        handle.write(os.environ["XDG_STATE_HOME"] + "\\n")
"""


def _run_isolation_class_in_child(
    class_name: str,
    env_overrides: Mapping[str, str],
    extra_args: Sequence[str] = (),
) -> subprocess.CompletedProcess[str]:
    """Run one class of this module in a child pytest that loads the real ``tests/conftest.py``.

    The child runs a sibling class, never the class that launched it, so it cannot recurse. A synthetic
    probe file would be collected without conftest, which is why the target is a class in this module.
    """
    env = scrubbed_child_env(os.environ)
    env.update(env_overrides)
    env["DEVBENCH_ISOLATION_CHILD"] = "1"
    repo_root = Path(__file__).resolve().parents[1]
    target = f"tests/{Path(__file__).name}::{class_name}"
    return subprocess.run(
        [sys.executable, "-m", "pytest", target, "-q", "-p", "no:cacheprovider", *extra_args],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )


def _state_home() -> Path:
    value = os.environ.get("XDG_STATE_HOME")
    assert value, "XDG_STATE_HOME must be set by conftest"
    return Path(value)


@pytest.mark.unit
class TestConftestForcesAnIsolatedWorkspace:
    @pytest.mark.parametrize("var", _ISOLATION_VARS)
    def test_isolation_var_points_into_a_temporary_directory(self, var: str) -> None:
        """Every path devbench writes through must live under the OS temp root."""
        value = os.environ.get(var)
        assert value, f"{var} must be set by conftest"
        temp_root = Path(tempfile.gettempdir()).resolve()
        assert Path(value).resolve().is_relative_to(temp_root), (
            f"{var}={value!r} resolves outside {temp_root}; a test run could write to a real workspace"
        )

    def test_workspace_root_is_a_devbench_test_workspace(self) -> None:
        root = Path(os.environ["DEVBENCH_WORKSPACE_ROOT"])
        assert root.name.startswith("devbench-test-workspace-"), (
            f"DEVBENCH_WORKSPACE_ROOT={root} is not the per-run isolated workspace"
        )

    def test_log_file_is_inside_the_isolated_workspace(self) -> None:
        root = Path(os.environ["DEVBENCH_WORKSPACE_ROOT"]).resolve()
        log = Path(os.environ["DEVBENCH_LOG_FILE"]).resolve()
        assert log.is_relative_to(root), f"log {log} escapes the isolated workspace {root}"

    def test_config_path_is_the_test_fixture_not_an_inherited_one(self) -> None:
        config = Path(os.environ["DEVBENCH_CONFIG_PATH"]).resolve()
        assert config.name == "test_devbench.yaml"
        assert config.is_relative_to(Path(__file__).parent.resolve())

    def test_session_name_is_not_inherited(self) -> None:
        """A session name routes logs into a per-session tree under the workspace root."""
        assert "DEVBENCH_SESSION_NAME" not in os.environ


@pytest.mark.unit
class TestAmbientEnvironmentCannotSteerTheSuite:
    """The core guarantee: a hostile ambient env must not be honoured."""

    def test_inherited_workspace_root_is_overridden_not_adopted(self, tmp_path: Path) -> None:
        """Re-run the isolation assertions in a child pytest with a decoy workspace exported.

        This is the exact failure mode: the value was exported, ``setdefault``
        saw it already present, and every test then resolved paths beneath it.
        The child runs the sibling class in this module, so it loads the real
        ``tests/conftest.py`` rather than a synthetic probe that pytest would
        collect without it.
        """
        decoy = tmp_path / "live-workspace"
        (decoy / ".devbench").mkdir(parents=True)
        decoy_log = decoy / "orchestrator.log"
        decoy_log.write_text("pre-existing operator log line\n", encoding="utf-8")

        result = _run_isolation_class_in_child(
            "TestConftestForcesAnIsolatedWorkspace",
            {
                "DEVBENCH_WORKSPACE_ROOT": str(decoy),
                "DEVBENCH_PROJECT_ROOT": str(decoy),
                "DEVBENCH_LOG_FILE": str(decoy_log),
                "DEVBENCH_SESSION_NAME": "decoy-session",
            },
        )

        assert result.returncode == 0, "conftest adopted the ambient workspace root:\n" + result.stdout + result.stderr
        # The decoy must be untouched: identical content, no new files.
        assert decoy_log.read_text(encoding="utf-8") == "pre-existing operator log line\n"
        assert list((decoy / ".devbench").iterdir()) == []


@pytest.mark.unit
class TestConftestIsolatesPushBrokerState:
    """Every test gets a private broker state directory, a dummy token and no broker variables.

    Run in-process by the suite and in a child pytest by the two classes below, which export hostile
    ambient values first. Nothing here may launch a child pytest: the child runs this whole class.
    """

    def test_xdg_state_home_is_an_existing_empty_directory(self) -> None:
        state_home = _state_home()
        assert state_home.is_dir(), f"XDG_STATE_HOME={state_home} is not an existing directory"
        assert list(state_home.iterdir()) == [], f"XDG_STATE_HOME={state_home} is not fresh"

    def test_xdg_state_home_is_under_tmp(self) -> None:
        state_home = _state_home()
        assert state_home.is_relative_to(_STATE_DIR_ROOT), f"XDG_STATE_HOME={state_home} is outside {_STATE_DIR_ROOT}"

    def test_xdg_state_home_is_short_enough_for_a_unix_socket(self) -> None:
        state_home = str(_state_home())
        assert len(state_home) <= _STATE_DIR_MAX_LENGTH, (
            f"XDG_STATE_HOME={state_home} is {len(state_home)} characters, over {_STATE_DIR_MAX_LENGTH}"
        )

    def test_xdg_state_home_is_not_the_ambient_value(self) -> None:
        assert str(_state_home()) != _AMBIENT_XDG_STATE_HOME, "conftest adopted the ambient XDG_STATE_HOME"

    def test_gh_token_is_the_dummy(self) -> None:
        assert os.environ.get("GH_TOKEN") == _DUMMY_GH_TOKEN

    def test_token_file_is_an_absent_path_inside_the_state_directory(self) -> None:
        token_file = config.GH_TOKEN_FILE
        assert not token_file.exists(), f"{token_file} exists, so a test could read a real token from it"
        assert token_file.is_relative_to(_state_home()), f"{token_file} is not inside the isolated state directory"

    def test_get_gh_token_resolves_to_the_dummy(self) -> None:
        """Behavioural pin: the token file is read first, so a real file would win over the env var."""
        assert config.get_gh_token() == _DUMMY_GH_TOKEN

    def test_no_broker_variable_is_set(self) -> None:
        leaked = sorted(name for name in os.environ if name.startswith(_BROKER_ENV_PREFIX))
        assert leaked == [], f"ambient broker variables reached the suite: {leaked}"


@pytest.mark.unit
class TestConftestNeutralisesTheAgentSandboxPreflight:
    """Every test runs with the sandbox preflight and the credential sweep replaced by seams that report nothing.

    Without this an in-process ``check`` or ``start`` test would depend on the machine's sandbox support and on what
    its home directory holds. ``TestAgentSandboxPreflightNeutraliser`` in ``tests/test_cli.py`` pins the other half:
    that the real commands go through the seams.
    """

    def test_the_fixture_applies_to_every_test_without_being_requested(self, request: pytest.FixtureRequest) -> None:
        assert "_neutralise_agent_sandbox_preflight" in request.fixturenames

    def test_the_sandbox_preflight_reports_nothing_even_where_the_tools_are_missing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from devbench import cli

        monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
        monkeypatch.setenv("PATH", str(tmp_path))

        assert cli._sandbox_preflight_errors() == []

    def test_the_credential_sweep_reports_nothing_and_starts_no_scan(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from devbench import cli, secret_scan

        def _no_scan(**kwargs: object) -> None:
            raise AssertionError("the sweep scanned under the suite-wide fixture")

        monkeypatch.setattr(secret_scan, "sweep_agent_readable", _no_scan)

        assert cli._credential_sweep_errors(cli.RUNTIME_CONFIG) == []

    def test_the_policy_preparation_hands_back_empty_settings_for_the_run_directory_it_is_given(
        self, tmp_path: Path
    ) -> None:
        from devbench import cli

        assert cli._prepare_agent_sandbox(None, tmp_path) == cli._AgentSandboxRun(settings="{}", run_root=tmp_path)

    def test_both_new_seams_apply_to_every_test_without_being_requested(self, request: pytest.FixtureRequest) -> None:
        assert "_neutralise_docker_proxy" in request.fixturenames
        assert "_neutralise_socket_proof" in request.fixturenames

    def test_the_docker_proxy_starts_nothing_and_looks_for_no_daemon(self, tmp_path: Path) -> None:
        from contextlib import ExitStack

        from devbench import cli, docker_probe, docker_proxy

        def _nothing(*args: object, **kwargs: object) -> None:
            raise AssertionError("the proxy seam reached the real work")

        with (
            pytest.MonkeyPatch.context() as patched,
            ExitStack() as stack,
        ):
            patched.setattr(docker_proxy, "DockerProxy", _nothing)
            patched.setattr(docker_probe, "ping_daemon", _nothing)
            assert cli._start_docker_proxy("default", tmp_path, stack) is None

    def test_the_socket_proof_runs_no_canary_and_looks_for_no_runtime(self, tmp_path: Path) -> None:
        from devbench import cli, sandbox_canary

        def _nothing(*args: object, **kwargs: object) -> None:
            raise AssertionError("the proof seam reached the real work")

        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(cli.platform, "system", lambda: "Linux")
            patched.setattr(sandbox_canary, "locate_runtime", _nothing)
            patched.setattr(sandbox_canary, "prove_hidden", _nothing)
            cli._prove_sockets_hidden(cli._AgentSandboxRun(settings="{}", run_root=tmp_path))


@pytest.mark.unit
class TestConftestNeutralisesCheckpointMirroring:
    """Every test runs with the checkpoint mirror switched off, so no test reaches a push broker by accident.

    The key defaults to on, so without the fixture the real-git claim tests and the stop-handler tests would each ask
    a broker to fetch from the repository's configured remote. ``TestTheCheckpointMirrorSeam`` in ``tests/test_cli.py``
    pins the other half: that the wrapper reads the patched name at call time.
    """

    def test_the_fixture_applies_to_every_test_without_being_requested(self, request: pytest.FixtureRequest) -> None:
        assert "_neutralise_checkpoint_mirroring" in request.fixturenames

    def test_a_plain_test_sees_the_key_off(self) -> None:
        from devbench import config

        assert config.PUSH_CHECKPOINTS is False

    def test_the_wrapper_returns_false_and_an_attempted_mirror_would_fail_the_test(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from devbench import cli
        from devbench.github.git_ops import GitOpsService

        def _no_mirror(*args: object, **kwargs: object) -> None:
            raise AssertionError("a mirror ran under the suite-wide fixture")

        monkeypatch.setattr(GitOpsService, "mirror_checkpoints", _no_mirror)

        assert cli._mirror_checkpoints_best_effort("example-org/git-repo", tmp_path, ["E1-F1-S1-T1"]) is False

    def test_the_fixture_sets_the_attribute_without_requiring_it_to_exist(self) -> None:
        text = (Path(__file__).parent / "conftest.py").read_text(encoding="utf-8")

        assert 'monkeypatch.setattr("devbench.config.PUSH_CHECKPOINTS", False, raising=False)' in text


@pytest.mark.unit
class TestAmbientPushBrokerStateCannotSteerTheSuite:
    def test_inherited_broker_state_and_token_are_overridden_not_adopted(self, tmp_path: Path) -> None:
        """Re-run the isolation assertions in a child pytest with every hostile ambient value exported.

        Same failure mode as the workspace root: a value exported by the developer's shell must be
        replaced by conftest, not honoured. A broker adopting the decoy state directory would write its
        socket and staging repositories into the developer's real state, and one adopting the ambient
        token would read the developer's real credential.
        """
        decoy = tmp_path / "ambient-state-home"
        decoy.mkdir()

        result = _run_isolation_class_in_child(
            _PUSH_BROKER_CLASS,
            {
                "XDG_STATE_HOME": str(decoy),
                "GH_TOKEN": "hostile-ambient-gh-token",
                "DEVBENCH_BROKER_SOCKET": str(decoy / "broker.sock"),
                "DEVBENCH_BROKER_KEY": "hostile-ambient-broker-key",
            },
        )

        assert result.returncode == 0, "conftest adopted ambient push broker state:\n" + result.stdout + result.stderr
        assert list(decoy.iterdir()) == [], "the child run wrote into the ambient state directory"


@pytest.mark.unit
class TestPushBrokerStateDirectoryLifecycle:
    def test_each_test_gets_its_own_directory_and_it_is_removed_at_teardown(self, tmp_path: Path) -> None:
        """Observe the directories from outside the child, because the child cannot see its own teardown."""
        record = tmp_path / "state-dirs.txt"
        plugin_dir = tmp_path / "plugin"
        plugin_dir.mkdir()
        (plugin_dir / "state_dir_recorder.py").write_text(
            _STATE_DIR_RECORDER.format(record=str(record)), encoding="utf-8"
        )
        python_path = os.pathsep.join(filter(None, [str(plugin_dir), os.environ.get("PYTHONPATH")]))

        result = _run_isolation_class_in_child(
            _PUSH_BROKER_CLASS,
            {"PYTHONPATH": python_path},
            extra_args=("-p", "state_dir_recorder"),
        )

        assert result.returncode == 0, "the isolation class failed in the child run:\n" + result.stdout + result.stderr
        recorded = record.read_text(encoding="utf-8").splitlines()
        assert len(recorded) > 1, "the child recorded fewer than two tests, so reuse cannot be detected"
        assert len(set(recorded)) == len(recorded), f"a state directory was reused across tests: {recorded}"
        survivors = [path for path in recorded if Path(path).exists()]
        assert survivors == [], f"state directories survived teardown: {survivors}"


# A child-pytest plugin that records the value of each probed environment variable once every fixture is
# set up, so the parent can check which parts of its own environment reached the child.
_ENVIRONMENT_RECORDER = """\
import json
import os
from pathlib import Path


def pytest_runtest_call(item):
    values = {{name: os.environ.get(name) for name in {probes!r}}}
    Path({record!r}).write_text(json.dumps(values), encoding="utf-8")
"""

_XDIST_AND_COVERAGE_STATE = {
    "PYTEST_XDIST_WORKER": "gw9",
    "PYTEST_XDIST_WORKER_COUNT": "10",
    "PYTEST_XDIST_TESTRUNUID": "decoy-run",
    "COVERAGE_FILE": "decoy-coverage-file",
    "COV_CORE_SOURCE": "decoy-source",
    "PYTEST_ADDOPTS": "-p no:cacheprovider",
}
_UNRELATED_NAME = "SUITE_SUPPORT_UNRELATED_PROBE"
_UNRELATED_VALUE = "kept"


@pytest.mark.unit
class TestTheChildPytestDoesNotInheritXdistOrCoverageState:
    """A parent run under xdist and coverage must not make its child pytest a worker or make it measure coverage."""

    @pytest.fixture(scope="class")
    def child_environment(self, tmp_path_factory: pytest.TempPathFactory) -> dict[str, str | None]:
        work = tmp_path_factory.mktemp("child-environment")
        record = work / "environment.json"
        (work / "environment_recorder.py").write_text(
            _ENVIRONMENT_RECORDER.format(probes=[*_XDIST_AND_COVERAGE_STATE, _UNRELATED_NAME], record=str(record)),
            encoding="utf-8",
        )
        python_path = os.pathsep.join(filter(None, [str(work), os.environ.get("PYTHONPATH")]))
        with pytest.MonkeyPatch.context() as patched:
            for name, value in _XDIST_AND_COVERAGE_STATE.items():
                patched.setenv(name, value)
            patched.setenv(_UNRELATED_NAME, _UNRELATED_VALUE)
            result = _run_isolation_class_in_child(
                "TestConftestForcesAnIsolatedWorkspace",
                {"PYTHONPATH": python_path},
                extra_args=("-p", "environment_recorder"),
            )
        assert result.returncode == 0, "the isolation class failed in the child run:\n" + result.stdout + result.stderr
        recorded: dict[str, str | None] = json.loads(record.read_text(encoding="utf-8"))
        return recorded

    @pytest.mark.parametrize("name", _XDIST_AND_COVERAGE_STATE)
    def test_the_child_does_not_see_the_parents_state(
        self, child_environment: dict[str, str | None], name: str
    ) -> None:
        assert child_environment[name] is None, f"{name} reached the child pytest"

    def test_the_child_still_sees_an_unrelated_variable(self, child_environment: dict[str, str | None]) -> None:
        assert child_environment[_UNRELATED_NAME] == _UNRELATED_VALUE
