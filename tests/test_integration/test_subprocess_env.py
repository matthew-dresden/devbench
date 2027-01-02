"""Pins the environment ``seed_workspace`` hands to its ``devbench`` subprocesses (spec 2, Section 10.2 rule 1).

Spec 2 Section 4.15 (E1-F0-S3-T1) adds a push broker that keeps staging repositories under
``$XDG_STATE_HOME``. No broker code exists yet, so this closes the hazard in advance. Once the broker lands,
a ``devbench git-ops`` subprocess that inherited the test process's value, or the developer's, would write
that state outside the test. So every seeded workspace gets a private state directory under its own
``tmp_path``. The credential guarantees the environment already made (no inherited ``DEVBENCH_`` setting,
a dummy ``GH_TOKEN``, a token file that does not exist) are asserted next to it, each against a hostile
ambient value so the assertion can fail.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pytest
from test_integration.conftest import SeededWorkspace

#: Where the developer's real state directory is by default. Only ever used as a string: nothing is
#: created, read or written there.
DEVELOPER_STATE_HOME = str(Path.home() / ".local" / "state")


def test_state_home_is_a_directory_under_the_tests_tmp_path(
    seed_workspace: Callable[..., SeededWorkspace], tmp_path: Path
) -> None:
    """The state directory is under this test's own ``tmp_path``, which also makes it unique per test.

    pytest gives every test a distinct ``tmp_path``, so a state directory that is under it cannot be the one
    any other test was given. That is how AC-ENV-2's "differs between two tests" is pinned, with no state
    shared between tests and no dependence on the order they run in.
    """
    env = seed_workspace().env

    assert "XDG_STATE_HOME" in env, "the subprocess environment does not name a state directory"
    state_home = Path(env["XDG_STATE_HOME"])
    assert state_home.is_absolute()
    assert state_home != tmp_path, "the state directory must be a directory under tmp_path, not tmp_path itself"
    assert state_home.is_relative_to(tmp_path), f"{state_home} is outside this test's tmp_path {tmp_path}"


def test_state_home_differs_from_the_value_the_test_process_exports(
    seed_workspace: Callable[..., SeededWorkspace],
) -> None:
    exported = os.environ.get("XDG_STATE_HOME")
    assert exported, "the test process exports no XDG_STATE_HOME, so there is nothing to differ from"

    assert seed_workspace().env.get("XDG_STATE_HOME") != exported


@pytest.mark.parametrize("ambient", [DEVELOPER_STATE_HOME, None], ids=["developer-state-home", "unset"])
def test_state_home_ignores_the_ambient_value(
    seed_workspace: Callable[..., SeededWorkspace],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    ambient: str | None,
) -> None:
    if ambient is None:
        monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    else:
        monkeypatch.setenv("XDG_STATE_HOME", ambient)
    assert os.environ.get("XDG_STATE_HOME") == ambient, "the test failed to set up the ambient value"

    state_home = seed_workspace().env.get("XDG_STATE_HOME")

    assert state_home is not None, "the subprocess environment does not name a state directory"
    assert state_home != ambient
    assert Path(state_home).is_relative_to(tmp_path)


def test_no_devbench_setting_is_inherited(
    seed_workspace: Callable[..., SeededWorkspace], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEVBENCH_AMBIENT_ONLY", "from-the-test-process")
    monkeypatch.setenv("DEVBENCH_CLAUDE_MODEL", "ambient-model")
    ambient = {name: value for name, value in os.environ.items() if name.startswith("DEVBENCH_")}
    assert len(ambient) > 2, "the test process exports no DEVBENCH_ settings, so nothing could be inherited"

    env = seed_workspace().env

    inherited = sorted(name for name, value in ambient.items() if env.get(name) == value)
    assert inherited == [], f"DEVBENCH_ settings inherited from the test process: {inherited}"
    assert "DEVBENCH_AMBIENT_ONLY" not in env
    assert env["DEVBENCH_CLAUDE_MODEL"] == "test-model"


def test_github_token_is_the_dummy(
    seed_workspace: Callable[..., SeededWorkspace], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "ambient-token")

    assert seed_workspace().env["GH_TOKEN"] == "dummy-token"


def test_token_file_names_an_absent_file(
    seed_workspace: Callable[..., SeededWorkspace], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ambient_token_file = tmp_path / "ambient-token-file"
    ambient_token_file.write_text("ambient-credential\n", encoding="utf-8")
    monkeypatch.setenv("DEVBENCH_GH_TOKEN_FILE", str(ambient_token_file))

    token_file = Path(seed_workspace().env["DEVBENCH_GH_TOKEN_FILE"])

    assert token_file != ambient_token_file
    assert not token_file.exists(), f"{token_file} exists, so a token could be read from it"
