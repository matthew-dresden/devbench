"""Tests for the sandbox canary: the runtime lookup, the prerequisite messages, the settings and the proof protocol.

No test here starts a process. The protocol runs against scripted children (a function the test passes as the
spawner) that see the same target description as the real child and act on the parent's real listeners, so every
verdict is checked against the evidence the parent itself collects. The source of the real child runs in this process,
against real listeners and a stand-in for the proxy of the runtime.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import runpy
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from devbench import constants, sandbox_canary
from devbench.constants import (
    AGENT_RUN_DIR_PREFIX,
    AGENT_SANDBOX_LINUX_DOC,
    AGENT_SANDBOX_PROBE_TIMEOUT_SECONDS,
    SANDBOX_CANARY_CHILD_SOURCE,
    SANDBOX_CANARY_DIR_PREFIX,
    SANDBOX_CANARY_STDERR_MAX_CHARS,
    SANDBOX_MASK_TEMP_DIR,
    SANDBOX_RUNTIME_PACKAGE_NAME,
    SANDBOX_RUNTIME_VERSION,
)

LINUX = "Linux"
DOC = AGENT_SANDBOX_LINUX_DOC
NODE_ADVICE = "Install Node.js 20.11 or later (https://nodejs.org/en/download or your package manager)"
INSTALL = f"npm install --global --ignore-scripts {SANDBOX_RUNTIME_PACKAGE_NAME}@{SANDBOX_RUNTIME_VERSION}"
CANARY_DOC = "docs/git-ops-modes.md#who-can-push"
# The abstract-namespace name of a canary belongs to the whole network namespace, so test workers that run at the same
# time, and other test runs on the machine, need ids that differ: one random id per process.
RUN_ID = uuid.uuid4().hex[:8]

Behaviour = Callable[[Mapping[str, Any], int], dict[str, bool]]


# ---------------------------------------------------------------------------
# Helpers: a layout the way an npm global install makes it, a node, and short directories for socket paths
# ---------------------------------------------------------------------------


def _install_runtime(
    prefix: Path,
    *,
    version: str | None = SANDBOX_RUNTIME_VERSION,
    name: str = SANDBOX_RUNTIME_PACKAGE_NAME,
    package_text: str | None = None,
) -> str:
    """Lay out ``bin/srt`` as a link into ``lib/node_modules/<package>/dist/cli.js`` and return the ``bin`` folder."""
    package = prefix / "lib" / "node_modules" / SANDBOX_RUNTIME_PACKAGE_NAME
    (package / "dist").mkdir(parents=True)
    (package / "dist" / "cli.js").write_text("#!/usr/bin/env node\n", encoding="utf-8")
    (package / "dist" / "cli.js").chmod(0o755)
    if package_text is not None:
        (package / "package.json").write_text(package_text, encoding="utf-8")
    else:
        content: dict[str, Any] = {"name": name}
        if version is not None:
            content["version"] = version
        (package / "package.json").write_text(json.dumps(content), encoding="utf-8")
    (prefix / "bin").mkdir()
    (prefix / "bin" / "srt").symlink_to(package / "dist" / "cli.js")
    return str(prefix / "bin")


def _install_node(folder: Path) -> str:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "node").write_text("#!/bin/sh\n", encoding="utf-8")
    (folder / "node").chmod(0o755)
    return str(folder)


def _node_prints(text: str) -> Callable[[str], str]:
    def _run(command: str) -> str:
        assert command.endswith("node")
        return text

    return _run


def _node_raises(error: BaseException) -> Callable[[str], str]:
    def _run(command: str) -> str:
        raise error

    return _run


@pytest.fixture
def short_dir() -> Iterator[Path]:
    """A short directory in the fixed temp directory: a Unix socket path is limited to about a hundred characters."""
    directory = Path(tempfile.mkdtemp(prefix="cn-", dir=SANDBOX_MASK_TEMP_DIR))
    try:
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _connect_to(path: str) -> bool:
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(2)
    try:
        client.connect(path)
        return True
    except OSError:
        return False
    finally:
        client.close()


def _connect_abstract(name: str) -> None:
    client = socket.socket(socket.AF_UNIX)
    try:
        client.connect("\0" + name)
    finally:
        client.close()


def _connect_tcp(port: int) -> None:
    socket.create_connection(("127.0.0.1", port), timeout=2).close()


# ---------------------------------------------------------------------------
# The lookup of the runtime
# ---------------------------------------------------------------------------


class TestLocateRuntime:
    @pytest.mark.unit
    def test_the_launcher_of_a_global_install_is_found_with_its_version_through_the_link(self, tmp_path: Path) -> None:
        folder = _install_runtime(tmp_path)
        runtime = sandbox_canary.locate_runtime(folder, SANDBOX_RUNTIME_VERSION)
        assert runtime.command == Path(folder) / "srt"
        assert runtime.version == SANDBOX_RUNTIME_VERSION

    @pytest.mark.unit
    def test_no_launcher_on_the_path_is_a_missing_runtime(self, tmp_path: Path) -> None:
        with pytest.raises(sandbox_canary.RuntimeMissingError):
            sandbox_canary.locate_runtime(str(tmp_path), SANDBOX_RUNTIME_VERSION)

    @pytest.mark.unit
    @pytest.mark.parametrize("found", ["0.0.70", "0.0.68", "0.0.69-rc.1", "1.0.0", "0.0.690"])
    def test_any_version_but_the_exact_one_is_refused_and_names_the_version_found(
        self, tmp_path: Path, found: str
    ) -> None:
        folder = _install_runtime(tmp_path, version=found)
        with pytest.raises(sandbox_canary.RuntimeWrongVersionError) as caught:
            sandbox_canary.locate_runtime(folder, SANDBOX_RUNTIME_VERSION)
        assert caught.value.found == found
        assert caught.value.command == Path(folder) / "srt"

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("kwargs", "reason"),
        [
            ({"package_text": "this is not json"}, "package.json"),
            ({"package_text": "[1, 2]"}, "package.json"),
            ({"version": None}, "no version"),
            ({"package_text": json.dumps({"name": SANDBOX_RUNTIME_PACKAGE_NAME, "version": 69})}, "no version"),
            ({"name": "another-package"}, SANDBOX_RUNTIME_PACKAGE_NAME),
        ],
        ids=["not-json", "not-an-object", "no-version", "version-not-text", "other-package"],
    )
    def test_a_package_file_that_cannot_give_the_version_is_unreadable_with_a_reason(
        self, tmp_path: Path, kwargs: dict[str, Any], reason: str
    ) -> None:
        folder = _install_runtime(tmp_path, **kwargs)
        with pytest.raises(sandbox_canary.RuntimeUnreadableError) as caught:
            sandbox_canary.locate_runtime(folder, SANDBOX_RUNTIME_VERSION)
        assert reason in caught.value.reason
        assert caught.value.command == Path(folder) / "srt"

    @pytest.mark.unit
    def test_a_launcher_with_no_package_file_above_it_is_unreadable(self, tmp_path: Path) -> None:
        folder = tmp_path / "bin"
        folder.mkdir()
        (tmp_path / "target.js").write_text("", encoding="utf-8")
        (tmp_path / "target.js").chmod(0o755)
        (folder / "srt").symlink_to(tmp_path / "target.js")
        with pytest.raises(sandbox_canary.RuntimeUnreadableError, match=r"no package\.json"):
            sandbox_canary.locate_runtime(str(folder), SANDBOX_RUNTIME_VERSION)

    @pytest.mark.unit
    def test_a_package_file_of_no_name_beside_the_launcher_is_passed_over_on_the_way_up(self, tmp_path: Path) -> None:
        folder = _install_runtime(tmp_path)
        package = tmp_path / "lib" / "node_modules" / SANDBOX_RUNTIME_PACKAGE_NAME
        (package / "dist" / "package.json").write_text(json.dumps({"type": "commonjs"}), encoding="utf-8")
        assert sandbox_canary.locate_runtime(folder, SANDBOX_RUNTIME_VERSION).version == SANDBOX_RUNTIME_VERSION

    @pytest.mark.unit
    def test_the_search_uses_the_path_given_and_never_the_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        right = _install_runtime(tmp_path / "right")
        wrong = _install_runtime(tmp_path / "wrong", version="9.9.9")
        monkeypatch.setenv("PATH", wrong)
        assert sandbox_canary.locate_runtime(right, SANDBOX_RUNTIME_VERSION).version == SANDBOX_RUNTIME_VERSION
        monkeypatch.setenv("PATH", right)
        with pytest.raises(sandbox_canary.RuntimeWrongVersionError):
            sandbox_canary.locate_runtime(wrong, SANDBOX_RUNTIME_VERSION)

    @pytest.mark.unit
    def test_the_first_folder_of_the_path_that_holds_a_launcher_wins(self, tmp_path: Path) -> None:
        first = _install_runtime(tmp_path / "first", version="9.9.9")
        second = _install_runtime(tmp_path / "second")
        with pytest.raises(sandbox_canary.RuntimeWrongVersionError):
            sandbox_canary.locate_runtime(os.pathsep.join([first, second]), SANDBOX_RUNTIME_VERSION)

    @pytest.mark.unit
    def test_the_version_is_read_from_the_package_file_and_never_from_the_launcher_output(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _no_process(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("the lookup must not run any program")

        monkeypatch.setattr(subprocess, "run", _no_process)
        monkeypatch.setattr(subprocess, "Popen", _no_process)
        folder = _install_runtime(tmp_path)
        assert sandbox_canary.locate_runtime(folder, SANDBOX_RUNTIME_VERSION).version == SANDBOX_RUNTIME_VERSION

    @pytest.mark.unit
    def test_a_launcher_found_through_a_relative_entry_of_the_path_is_a_missing_runtime(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_runtime(tmp_path)
        monkeypatch.chdir(tmp_path)
        with pytest.raises(sandbox_canary.RuntimeMissingError):
            sandbox_canary.locate_runtime("bin", SANDBOX_RUNTIME_VERSION)

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "path", [".", ".{sep}{bin}", "{sep}{bin}"], ids=["dot", "dot-then-absolute", "empty-then-absolute"]
    )
    def test_a_launcher_in_the_current_directory_wins_the_search_and_is_refused_not_passed_over(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
    ) -> None:
        elsewhere = _install_runtime(tmp_path / "elsewhere")
        here = tmp_path / "here"
        here.mkdir()
        (here / "srt").write_text("#!/bin/sh\n", encoding="utf-8")
        (here / "srt").chmod(0o755)
        package = {"name": SANDBOX_RUNTIME_PACKAGE_NAME, "version": SANDBOX_RUNTIME_VERSION}
        (here / "package.json").write_text(json.dumps(package), encoding="utf-8")
        monkeypatch.chdir(here)
        with pytest.raises(sandbox_canary.RuntimeMissingError):
            sandbox_canary.locate_runtime(path.format(sep=os.pathsep, bin=elsewhere), SANDBOX_RUNTIME_VERSION)


# ---------------------------------------------------------------------------
# The prerequisite messages, one per tool, node first
# ---------------------------------------------------------------------------


def _node_message(kind: str, detail: str = "") -> str:
    base = "agent sessions need node 20.11 or later on Linux and "
    advice = f"{NODE_ADVICE}; see {DOC}."
    return {
        "missing": f"{base}it is not on PATH. {advice}",
        "old": f"{base}the node on PATH is {detail}. {advice}",
        "unreadable": f"{base}its version could not be read ({detail}). {advice}",
    }[kind]


def _srt_message(kind: str, path: str = "", detail: str = "") -> str:
    pinned = SANDBOX_RUNTIME_VERSION
    return {
        "missing": f"agent sessions need srt, the launcher of sandbox runtime {pinned}, on Linux and it is not on "
        f"PATH. Install it with: {INSTALL} (it needs node); see {DOC}.",
        "wrong": f"agent sessions need sandbox runtime {pinned} and the srt on PATH ({path}) is version {detail}. "
        f"Install the pinned version with: {INSTALL}; see {DOC}.",
        "unreadable": f"agent sessions need sandbox runtime {pinned} and the version of the srt on PATH ({path}) could "
        f"not be read ({detail}). Install the pinned version with: {INSTALL}; see {DOC}.",
    }[kind]


class TestPrerequisiteErrors:
    @pytest.mark.unit
    @pytest.mark.parametrize("system", ["Darwin", "Windows", ""])
    def test_only_linux_needs_anything_and_nothing_runs_elsewhere(self, system: str) -> None:
        def _never(command: str) -> str:
            raise AssertionError("no program may run")

        assert sandbox_canary.prerequisite_errors(system, "", run_node=_never) == []

    @pytest.mark.unit
    def test_everything_present_and_right_gives_no_message(self, tmp_path: Path) -> None:
        path = os.pathsep.join([_install_node(tmp_path / "n"), _install_runtime(tmp_path / "r")])
        assert sandbox_canary.prerequisite_errors(LINUX, path, run_node=_node_prints("v20.11.1\n")) == []

    @pytest.mark.unit
    def test_both_tools_missing_gives_two_messages_node_first(self, tmp_path: Path) -> None:
        assert sandbox_canary.prerequisite_errors(LINUX, str(tmp_path), run_node=_node_prints("")) == [
            _node_message("missing"),
            _srt_message("missing"),
        ]

    @pytest.mark.unit
    def test_node_missing_alone_is_one_message_and_the_runtime_is_still_checked(self, tmp_path: Path) -> None:
        path = _install_runtime(tmp_path)
        assert sandbox_canary.prerequisite_errors(LINUX, path, run_node=_node_prints("")) == [_node_message("missing")]

    @pytest.mark.unit
    def test_the_runtime_missing_alone_is_one_message_and_node_is_still_checked(self, tmp_path: Path) -> None:
        path = _install_node(tmp_path)
        assert sandbox_canary.prerequisite_errors(LINUX, path, run_node=_node_prints("v22.4.0\n")) == [
            _srt_message("missing")
        ]

    @pytest.mark.unit
    def test_an_old_node_and_a_missing_runtime_give_both_messages_node_first(self, tmp_path: Path) -> None:
        path = _install_node(tmp_path)
        assert sandbox_canary.prerequisite_errors(LINUX, path, run_node=_node_prints("v18.19.1\n")) == [
            _node_message("old", "v18.19.1"),
            _srt_message("missing"),
        ]

    @pytest.mark.unit
    @pytest.mark.parametrize("printed", ["v20.11.0\n", "v20.11.1\n", "v22.4.0\n", "v26.15.1", "v20.11.0-nightly\n"])
    def test_node_at_the_minimum_or_newer_passes(self, tmp_path: Path, printed: str) -> None:
        path = os.pathsep.join([_install_node(tmp_path / "n"), _install_runtime(tmp_path / "r")])
        assert sandbox_canary.prerequisite_errors(LINUX, path, run_node=_node_prints(printed)) == []

    @pytest.mark.unit
    @pytest.mark.parametrize("printed", ["v20.10.9", "v18.19.1", "v19.99.99", "v20.9.0"])
    def test_node_older_than_the_minimum_names_the_version_found(self, tmp_path: Path, printed: str) -> None:
        path = os.pathsep.join([_install_node(tmp_path / "n"), _install_runtime(tmp_path / "r")])
        assert sandbox_canary.prerequisite_errors(LINUX, path, run_node=_node_prints(printed + "\n")) == [
            _node_message("old", printed)
        ]

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("runner", "reason"),
        [
            (_node_prints("welcome to a shell\n"), "it printed no version"),
            (_node_prints(""), "it printed no version"),
            (_node_prints("20.11.1"), "it printed no version"),
            (_node_raises(subprocess.CalledProcessError(1, ["node"])), "exit status 1"),
            (_node_raises(subprocess.TimeoutExpired(["node"], 10)), "did not finish within 10 seconds"),
            (_node_raises(PermissionError(13, "Permission denied")), "Permission denied"),
        ],
        ids=["junk", "empty", "no-v", "failed", "timed-out", "not-executable"],
    )
    def test_node_whose_version_cannot_be_read_is_one_message_with_the_reason(
        self, tmp_path: Path, runner: Callable[[str], str], reason: str
    ) -> None:
        path = os.pathsep.join([_install_node(tmp_path / "n"), _install_runtime(tmp_path / "r")])
        assert sandbox_canary.prerequisite_errors(LINUX, path, run_node=runner) == [_node_message("unreadable", reason)]

    @pytest.mark.unit
    @pytest.mark.parametrize("found", ["0.0.70", "0.0.68", "0.0.69-rc.1", "1.0.0"])
    def test_a_runtime_of_another_version_names_the_launcher_and_both_versions(
        self, tmp_path: Path, found: str
    ) -> None:
        folder = _install_runtime(tmp_path / "r", version=found)
        path = os.pathsep.join([_install_node(tmp_path / "n"), folder])
        assert sandbox_canary.prerequisite_errors(LINUX, path, run_node=_node_prints("v22.4.0\n")) == [
            _srt_message("wrong", str(Path(folder) / "srt"), found)
        ]

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("kwargs", "reason_fragment"),
        [
            ({"package_text": "{broken"}, "package.json"),
            ({"version": None}, "no version"),
            ({"name": "another-package"}, SANDBOX_RUNTIME_PACKAGE_NAME),
        ],
        ids=["not-json", "no-version", "other-package"],
    )
    def test_a_runtime_whose_version_cannot_be_read_is_one_message_with_the_reason(
        self, tmp_path: Path, kwargs: dict[str, Any], reason_fragment: str
    ) -> None:
        folder = _install_runtime(tmp_path / "r", **kwargs)
        path = os.pathsep.join([_install_node(tmp_path / "n"), folder])
        errors = sandbox_canary.prerequisite_errors(LINUX, path, run_node=_node_prints("v22.4.0\n"))
        assert len(errors) == 1
        start = f"agent sessions need sandbox runtime {SANDBOX_RUNTIME_VERSION} and the version of the srt on PATH ("
        assert errors[0].startswith(start + f"{Path(folder) / 'srt'}) could not be read (")
        assert reason_fragment in errors[0]
        assert errors[0].endswith(f"). Install the pinned version with: {INSTALL}; see {DOC}.")

    @pytest.mark.unit
    def test_the_lookups_use_the_path_argument_and_never_the_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        elsewhere = _install_node(tmp_path / "elsewhere")
        monkeypatch.setenv("PATH", os.pathsep.join([elsewhere, _install_runtime(tmp_path / "also")]))
        assert sandbox_canary.prerequisite_errors(LINUX, str(tmp_path / "empty"), run_node=_node_prints("")) == [
            _node_message("missing"),
            _srt_message("missing"),
        ]

    @pytest.mark.unit
    def test_the_default_node_check_runs_the_version_flag_with_the_probe_timeout_and_no_shell(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        recorded: dict[str, Any] = {}

        def _record(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            recorded.update(argv=argv, kwargs=kwargs)
            return subprocess.CompletedProcess(argv, 0, "v20.11.0\n", "")

        monkeypatch.setattr(subprocess, "run", _record)
        path = os.pathsep.join([_install_node(tmp_path / "n"), _install_runtime(tmp_path / "r")])
        assert sandbox_canary.prerequisite_errors(LINUX, path) == []
        assert recorded["argv"] == [str(tmp_path / "n" / "node"), "--version"]
        assert recorded["kwargs"]["timeout"] == AGENT_SANDBOX_PROBE_TIMEOUT_SECONDS
        assert recorded["kwargs"]["check"] is True
        assert recorded["kwargs"].get("shell", False) is False


# ---------------------------------------------------------------------------
# The settings of the runtime
# ---------------------------------------------------------------------------


def _policy(*, linux: bool = True) -> dict[str, Any]:
    network: dict[str, Any] = {"deniedDomains": ["api.github.com", "localhost", "127.0.0.1"]}
    if linux:
        network["allowAllUnixSockets"] = True
    else:
        network["allowUnixSockets"] = ["/run/broker.sock"]
    return {
        "sandbox": {
            "enabled": True,
            "network": network,
            "filesystem": {"denyRead": ["/hidden", "/tmp"], "allowWrite": ["/work", "/run-a/tmp"], "denyWrite": ["/w"]},
            "credentials": {"envVars": [{"name": "GH_TOKEN", "mode": "deny"}]},
        },
        "permissions": {"deny": ["Read(//hidden)"]},
    }


class TestRuntimeSettings:
    @pytest.mark.unit
    def test_the_three_lists_and_the_denied_domains_are_copied_and_the_allowed_domains_are_the_ones_given(self) -> None:
        settings = sandbox_canary.runtime_settings(_policy(), ["localhost", "127.0.0.1"])
        assert settings == {
            "filesystem": {"denyRead": ["/hidden", "/tmp"], "allowWrite": ["/work", "/run-a/tmp"], "denyWrite": ["/w"]},
            "network": {
                "allowedDomains": ["localhost", "127.0.0.1"],
                "deniedDomains": ["api.github.com", "localhost", "127.0.0.1"],
                "allowAllUnixSockets": True,
            },
            "mandatoryDenySearchDepth": 1,
        }

    @pytest.mark.unit
    def test_the_socket_rule_of_the_policy_is_carried_over_as_it_is(self) -> None:
        settings = sandbox_canary.runtime_settings(_policy(linux=False), ["example.invalid"])
        assert settings["network"]["allowUnixSockets"] == ["/run/broker.sock"]
        assert "allowAllUnixSockets" not in settings["network"]

    @pytest.mark.unit
    def test_no_other_key_of_the_policy_reaches_the_settings(self) -> None:
        settings = sandbox_canary.runtime_settings(_policy(), ["localhost"])
        assert set(settings) == {"filesystem", "network", "mandatoryDenySearchDepth"}
        text = json.dumps(settings)
        assert "credentials" not in text
        assert "permissions" not in text
        assert "allowRead" not in text
        assert "ripgrep" not in text

    @pytest.mark.unit
    def test_the_lists_are_copies_and_the_policy_is_left_alone(self) -> None:
        policy = _policy()
        settings = sandbox_canary.runtime_settings(policy, ["localhost"])
        settings["filesystem"]["denyRead"].append("/more")
        settings["network"]["deniedDomains"].append("more.example")
        assert policy == _policy()


# ---------------------------------------------------------------------------
# The proof protocol, against scripted children
# ---------------------------------------------------------------------------


def _all_unreachable(spec: Mapping[str, Any], phase: int) -> dict[str, bool]:
    """What a sandbox that hides everything reports: the targets of the phase, none reached."""
    if phase == 2:
        return dict.fromkeys(spec["after"], False)
    keys = [*spec["before"], "abstract", "loopback", *(f"proxy:{name}" for name in spec["proxy_names"])]
    if spec["ssh"]:
        keys.append("ssh-agent")
    return dict.fromkeys(keys, False)


def _reporting(*reached: str) -> Behaviour:
    """A child that says it reached the named targets (in the phase that has them) without touching a listener."""

    def _behave(spec: Mapping[str, Any], phase: int) -> dict[str, bool]:
        return {key: key in reached for key in _all_unreachable(spec, phase)}

    return _behave


def _touching(kind: str) -> Behaviour:
    """A child that really connects to the listeners of one kind and says that it reached nothing."""

    def _behave(spec: Mapping[str, Any], phase: int) -> dict[str, bool]:
        if kind == "before" and phase == 1:
            assert all(_connect_to(path) for path in spec["before"].values())
        if kind == "after" and phase == 2:
            assert all(_connect_to(path) for path in spec["after"].values())
        if kind == "abstract" and phase == 1:
            _connect_abstract(spec["abstract"])
        if kind == "loopback" and phase == 1:
            _connect_tcp(spec["port"])
        if kind == "proxy" and phase == 1:
            _connect_tcp(spec["proxy_port"])
        return _all_unreachable(spec, phase)

    return _behave


class ScriptedChild:
    """A child that answers from the target description in its command line and acts on the parent's listeners."""

    def __init__(
        self,
        argv: Sequence[str],
        env: Mapping[str, str],
        cwd: Path,
        behaviour: Behaviour,
        *,
        exit_code: int | None = 0,
        stderr: str = "",
        skip_phase: int | None = None,
        controls: Mapping[str, bool] | None = None,
        connect_control: bool = True,
    ) -> None:
        self.argv = list(argv)
        self.spec: dict[str, Any] = json.loads(argv[-1])
        self.env = dict(env)
        self.cwd = cwd
        self.behaviour = behaviour
        self.exit_code = exit_code
        self.stderr = stderr
        self.skip_phase = skip_phase
        self.controls = dict(controls or {})
        self.connect_control = connect_control
        self.phase = 0
        self.stopped = False
        self.timeouts: list[float] = []
        self.written: list[str] = []
        self.after_existed_at_phase_one: list[bool] = []
        self.after_existed_at_go: list[bool] = []

    def read_line(self, timeout: float) -> str | None:
        self.timeouts.append(timeout)
        self.phase += 1
        if self.skip_phase == self.phase:
            return None
        if self.phase == 1:
            self.after_existed_at_phase_one = [Path(path).exists() for path in self.spec["after"].values()]
            if self.connect_control:
                assert _connect_to(self.spec["control"])
            controls = {"control-socket": True, "write-per-run-tmp": True, "own-loopback": True, **self.controls}
            return json.dumps({"phase": 1, "targets": self.behaviour(self.spec, 1), "controls": controls})
        return json.dumps({"phase": 2, "targets": self.behaviour(self.spec, 2)})

    def write_line(self, text: str) -> None:
        self.written.append(text)
        self.after_existed_at_go = [Path(path).exists() for path in self.spec["after"].values()]

    def finish(self, timeout: float) -> int | None:
        self.timeouts.append(timeout)
        return self.exit_code

    def stderr_first_line(self) -> str:
        return self.stderr

    def stop(self) -> None:
        self.stopped = True


class Harness:
    """One canary run: the directories it works in, the scripted child and the spawner that makes it."""

    def __init__(self, base: Path, *, run_id: str = RUN_ID, roots: Sequence[Path] | None = None) -> None:
        self.run_id = run_id
        self.run_root = base / f"{AGENT_RUN_DIR_PREFIX}{run_id}"
        (self.run_root / "tmp").mkdir(parents=True)
        if roots is None:
            roots = [base / "a", base / "b"]
            for root in roots:
                root.mkdir()
        self.roots = list(roots)
        self.children: list[ScriptedChild] = []
        self.behaviour: Behaviour = _all_unreachable
        self.child_options: dict[str, Any] = {}
        self.child_class: type[ScriptedChild] = ScriptedChild
        self.environ: dict[str, str] = {"PATH": "/usr/bin", "HOME": str(base / "home")}
        self.runtime = sandbox_canary.Runtime(command=base / "bin" / "srt", version=SANDBOX_RUNTIME_VERSION)

    def spawn(self, argv: Sequence[str], env: Mapping[str, str], cwd: Path) -> ScriptedChild:
        child = self.child_class(argv, env, cwd, self.behaviour, **self.child_options)
        self.children.append(child)
        return child

    def prove(self, **overrides: Any) -> list[str]:
        arguments: dict[str, Any] = {
            "runtime": self.runtime,
            "policy": _policy(),
            "run_root": self.run_root,
            "run_id": self.run_id,
            "roots": self.roots,
            "environ": self.environ,
            "spawn": self.spawn,
        }
        arguments.update(overrides)
        return sandbox_canary.prove_hidden(**arguments)

    def assert_clean(self) -> None:
        """Nothing of the canary is left: no directory in a root, no settings directory, nothing in the tmp."""
        for root in self.roots:
            assert [entry.name for entry in root.iterdir() if entry.name.startswith(SANDBOX_CANARY_DIR_PREFIX)] == []
        assert list((self.run_root / "tmp").iterdir()) == []
        assert [entry.name for entry in self.run_root.iterdir()] == ["tmp"]


@pytest.fixture
def harness(short_dir: Path) -> Harness:
    return Harness(short_dir)


class TestProveHidden:
    @pytest.mark.unit
    def test_every_target_unreachable_is_a_pass(self, harness: Harness) -> None:
        assert harness.prove() == []

    @pytest.mark.unit
    def test_the_child_is_the_launcher_with_the_settings_file_and_an_isolated_interpreter(
        self, harness: Harness
    ) -> None:
        harness.prove()
        (child,) = harness.children
        argv = child.argv
        assert argv[0] == str(harness.runtime.command)
        assert argv[1] == "-s"
        assert argv[3] == "--"
        assert argv[4:7] == [sys.executable, "-I", "-c"]
        assert argv[7] == SANDBOX_CANARY_CHILD_SOURCE
        assert isinstance(json.loads(argv[8]), dict)
        assert len(argv) == 9

    @pytest.mark.unit
    def test_the_environment_of_the_child_is_the_path_the_home_and_the_per_run_tmp_only(self, harness: Harness) -> None:
        harness.environ["SSH_AUTH_SOCK"] = "/not/a/socket"
        harness.environ["GH_TOKEN"] = "synthetic"
        harness.prove()
        (child,) = harness.children
        tmp = str(harness.run_root / "tmp")
        assert child.env == {
            "PATH": "/usr/bin",
            "HOME": harness.environ["HOME"],
            "TMPDIR": tmp,
            "CLAUDE_CODE_TMPDIR": tmp,
        }
        assert child.cwd == harness.run_root / "tmp"

    @pytest.mark.unit
    def test_a_name_missing_from_the_environment_is_left_out_and_never_invented(self, harness: Harness) -> None:
        del harness.environ["HOME"]
        del harness.environ["PATH"]
        harness.prove()
        assert set(harness.children[0].env) == {"TMPDIR", "CLAUDE_CODE_TMPDIR"}

    @pytest.mark.unit
    def test_the_settings_file_is_private_outside_the_tmp_directory_and_gone_afterwards(self, harness: Harness) -> None:
        seen: dict[str, Any] = {}
        original = harness.spawn

        def _look(argv: Sequence[str], env: Mapping[str, str], cwd: Path) -> ScriptedChild:
            settings = Path(argv[2])
            seen["settings"] = settings
            seen["mode"] = stat.S_IMODE(settings.parent.stat().st_mode)
            seen["text"] = json.loads(settings.read_text(encoding="utf-8"))
            seen["inside_tmp"] = (harness.run_root / "tmp") in settings.parents
            seen["inside_run"] = harness.run_root in settings.parents
            return original(argv, env, cwd)

        harness.prove(spawn=_look)
        assert seen["mode"] == 0o700
        assert seen["inside_run"]
        assert not seen["inside_tmp"]
        assert seen["text"]["network"]["allowedDomains"] == ["localhost", "127.0.0.1"]
        assert seen["text"]["network"]["deniedDomains"] == ["api.github.com", "localhost", "127.0.0.1"]
        assert seen["text"]["filesystem"] == {
            "denyRead": ["/hidden", "/tmp"],
            "allowWrite": ["/work", "/run-a/tmp"],
            "denyWrite": ["/w"],
        }
        assert not seen["settings"].exists()
        assert not seen["settings"].parent.exists()

    @pytest.mark.unit
    def test_the_targets_name_one_before_and_one_after_socket_per_root_in_a_canary_directory_of_the_run(
        self, harness: Harness
    ) -> None:
        harness.prove()
        spec = harness.children[0].spec
        for root in harness.roots:
            directory = root / f"{SANDBOX_CANARY_DIR_PREFIX}{RUN_ID}"
            assert spec["before"][f"before:{root}"] == str(directory / "before.sock")
            assert spec["after"][f"after:{root}"] == str(directory / "after.sock")
        assert len(spec["before"]) == len(spec["after"]) == len(harness.roots)
        assert spec["abstract"] == f"{SANDBOX_CANARY_DIR_PREFIX}{RUN_ID}"
        assert spec["control"] == str(harness.run_root / "tmp" / "control.sock")
        assert spec["write_check"] == str(harness.run_root / "tmp" / "control-write")
        assert spec["proxy_names"] == ["localhost", "127.0.0.1"]
        assert spec["host"] == "127.0.0.1"
        assert spec["connect_timeout"] == 2
        assert isinstance(spec["port"], int)
        assert isinstance(spec["proxy_port"], int)
        assert spec["port"] != spec["proxy_port"]

    @pytest.mark.unit
    def test_the_canary_directories_are_private_while_the_child_runs(self, harness: Harness) -> None:
        modes: list[int] = []

        def _look(spec: Mapping[str, Any], phase: int) -> dict[str, bool]:
            modes.extend(stat.S_IMODE(Path(path).parent.stat().st_mode) for path in spec["before"].values())
            return _all_unreachable(spec, phase)

        harness.behaviour = _look
        harness.prove()
        assert modes == [0o700] * (2 * len(harness.roots))

    @pytest.mark.unit
    def test_the_after_sockets_do_not_exist_when_phase_one_is_reported_and_do_when_go_is_read(
        self, harness: Harness
    ) -> None:
        harness.prove()
        (child,) = harness.children
        assert child.after_existed_at_phase_one == [False, False]
        assert child.after_existed_at_go == [True, True]
        assert child.written == ["go"]

    @pytest.mark.unit
    def test_an_ssh_agent_socket_wherever_the_variable_points_is_a_target_with_its_path(
        self, harness: Harness, short_dir: Path
    ) -> None:
        agent = short_dir / "agent.sock"
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(str(agent))
        listener.listen(1)
        harness.environ["SSH_AUTH_SOCK"] = str(agent)
        harness.behaviour = _reporting("ssh-agent")
        try:
            assert harness.prove() == [f"your ssh-agent socket ({agent})"]
            assert harness.children[0].spec["ssh"] == str(agent)
        finally:
            listener.close()

    @pytest.mark.unit
    @pytest.mark.parametrize("kind", ["unset", "empty", "missing", "not-a-socket"])
    def test_no_ssh_agent_target_exists_when_the_variable_names_no_socket(
        self, harness: Harness, short_dir: Path, kind: str
    ) -> None:
        value = {
            "unset": None,
            "empty": "",
            "missing": str(short_dir / "no-such.sock"),
            "not-a-socket": str(short_dir),
        }[kind]
        if value is not None:
            harness.environ["SSH_AUTH_SOCK"] = value
        assert harness.prove() == []
        assert harness.children[0].spec["ssh"] == ""

    @pytest.mark.unit
    def test_a_link_to_a_socket_is_a_target_because_the_connect_follows_it(
        self, harness: Harness, short_dir: Path
    ) -> None:
        real = short_dir / "real.sock"
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(str(real))
        listener.listen(1)
        link = short_dir / "link.sock"
        link.symlink_to(real)
        harness.environ["SSH_AUTH_SOCK"] = str(link)
        try:
            harness.prove()
            assert harness.children[0].spec["ssh"] == str(link)
        finally:
            listener.close()


class TestVerdict:
    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("key", "words"),
        [
            ("abstract", "an abstract-namespace socket"),
            ("loopback", "a loopback TCP port"),
            ("proxy:localhost", "a loopback TCP port through the network proxy"),
            ("proxy:127.0.0.1", "a loopback TCP port through the network proxy"),
        ],
    )
    def test_each_reported_connection_names_exactly_its_own_target(
        self, harness: Harness, key: str, words: str
    ) -> None:
        harness.behaviour = _reporting(key)
        assert harness.prove() == [words]

    @pytest.mark.unit
    def test_both_proxied_names_reaching_the_port_are_one_entry(self, harness: Harness) -> None:
        harness.behaviour = _reporting("proxy:localhost", "proxy:127.0.0.1")
        assert harness.prove() == ["a loopback TCP port through the network proxy"]

    @pytest.mark.unit
    def test_a_before_socket_that_the_child_reports_is_named_by_its_root(self, harness: Harness) -> None:
        root_a, root_b = harness.roots
        harness.behaviour = _reporting(f"before:{root_b}")
        assert harness.prove() == [f"a socket made before the sandbox started, in {root_b}"]
        harness.behaviour = _reporting(f"before:{root_a}", f"before:{root_b}")
        assert harness.prove() == [
            f"a socket made before the sandbox started, in {root_a}",
            f"a socket made before the sandbox started, in {root_b}",
        ]

    @pytest.mark.unit
    def test_an_after_socket_that_the_child_reports_is_named_by_its_root(self, harness: Harness) -> None:
        root_a, _ = harness.roots
        harness.behaviour = _reporting(f"after:{root_a}")
        assert harness.prove() == [f"a socket made after the sandbox started, in {root_a}"]

    @pytest.mark.unit
    def test_the_list_follows_the_order_of_the_table_whatever_the_order_of_the_reports(self, harness: Harness) -> None:
        root_a, root_b = harness.roots
        harness.behaviour = _reporting(
            "proxy:localhost", "loopback", "abstract", f"after:{root_b}", f"after:{root_a}", f"before:{root_a}"
        )
        assert harness.prove() == [
            f"a socket made before the sandbox started, in {root_a}",
            f"a socket made after the sandbox started, in {root_a}",
            f"a socket made after the sandbox started, in {root_b}",
            "an abstract-namespace socket",
            "a loopback TCP port",
            "a loopback TCP port through the network proxy",
        ]

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("kind", "expected"),
        [
            (
                "before",
                [
                    "a socket made before the sandbox started, in {a}",
                    "a socket made before the sandbox started, in {b}",
                ],
            ),
            (
                "after",
                ["a socket made after the sandbox started, in {a}", "a socket made after the sandbox started, in {b}"],
            ),
            ("abstract", ["an abstract-namespace socket"]),
            ("loopback", ["a loopback TCP port"]),
            ("proxy", ["a loopback TCP port through the network proxy"]),
        ],
    )
    def test_a_pending_connection_on_a_listener_counts_even_when_the_child_says_unreachable(
        self, harness: Harness, kind: str, expected: list[str]
    ) -> None:
        """The evidence of the parent does not depend on the report of the child."""
        harness.behaviour = _touching(kind)
        root_a, root_b = harness.roots
        assert harness.prove() == [line.format(a=root_a, b=root_b) for line in expected]


class TestCouldNotRun:
    @pytest.mark.unit
    def test_a_child_that_never_connected_to_the_control_socket_is_a_could_not_run_whatever_it_reports(
        self, harness: Harness
    ) -> None:
        harness.child_options = {"connect_control": False}
        with pytest.raises(sandbox_canary.CanaryCouldNotRunError, match="control"):
            harness.prove()

    @pytest.mark.unit
    @pytest.mark.parametrize("control", ["control-socket", "write-per-run-tmp", "own-loopback"])
    def test_a_failed_control_of_the_child_is_a_could_not_run_never_a_pass(
        self, harness: Harness, control: str
    ) -> None:
        harness.child_options = {"controls": {control: False}}
        with pytest.raises(sandbox_canary.CanaryCouldNotRunError, match=control):
            harness.prove()

    @pytest.mark.unit
    def test_a_control_that_is_missing_from_the_report_is_a_could_not_run(self, harness: Harness) -> None:
        class NoControls(ScriptedChild):
            def read_line(self, timeout: float) -> str | None:
                line = super().read_line(timeout)
                if line is None or self.phase != 1:
                    return line
                report = json.loads(line)
                del report["controls"]["own-loopback"]
                return json.dumps(report)

        harness.child_class = NoControls
        with pytest.raises(sandbox_canary.CanaryCouldNotRunError, match="own-loopback"):
            harness.prove()

    @pytest.mark.unit
    @pytest.mark.parametrize("phase", [1, 2])
    def test_a_child_that_prints_nothing_is_a_could_not_run_with_its_first_error_line(
        self, harness: Harness, phase: int
    ) -> None:
        harness.child_options = {"skip_phase": phase, "stderr": "Error: Sandbox dependencies not available: ripgrep"}
        with pytest.raises(sandbox_canary.CanaryCouldNotRunError) as caught:
            harness.prove()
        assert "printed nothing" in caught.value.reason
        assert "Error: Sandbox dependencies not available: ripgrep" in caught.value.reason

    @pytest.mark.unit
    def test_a_child_that_prints_nothing_and_says_nothing_still_names_the_failure(self, harness: Harness) -> None:
        harness.child_options = {"skip_phase": 1}
        with pytest.raises(sandbox_canary.CanaryCouldNotRunError) as caught:
            harness.prove()
        assert caught.value.reason == "the canary child printed nothing"

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "line",
        [
            "this is not json",
            '{"phase": 2, "targets": {}}',
            '{"phase": 1}',
            "[1]",
            '{"phase": 1, "targets": [], "controls": {}}',
            '{"phase": 1, "targets": {}, "controls": []}',
            '{"phase": 1, "targets": {}, "controls": {}}',
        ],
        ids=["garbage", "wrong-phase", "no-keys", "not-an-object", "targets-list", "controls-list", "no-targets"],
    )
    def test_a_line_of_the_wrong_shape_or_phase_is_a_could_not_run(self, harness: Harness, line: str) -> None:
        class Wrong(ScriptedChild):
            def read_line(self, timeout: float) -> str | None:
                return line

        harness.child_class = Wrong
        with pytest.raises(sandbox_canary.CanaryCouldNotRunError, match="not understood"):
            harness.prove()

    @pytest.mark.unit
    @pytest.mark.parametrize("damage", ["missing", "extra", "not-a-bool"])
    def test_a_report_that_does_not_cover_exactly_the_targets_is_a_could_not_run(
        self, harness: Harness, damage: str
    ) -> None:
        def _damaged(spec: Mapping[str, Any], phase: int) -> dict[str, Any]:
            targets: dict[str, Any] = dict(_all_unreachable(spec, phase))
            if phase == 1:
                if damage == "missing":
                    del targets["abstract"]
                elif damage == "extra":
                    targets["invented"] = False
                else:
                    targets["abstract"] = "no"
            return targets

        harness.behaviour = _damaged
        with pytest.raises(sandbox_canary.CanaryCouldNotRunError, match="not understood"):
            harness.prove()

    @pytest.mark.unit
    def test_a_second_report_that_does_not_cover_the_after_targets_is_a_could_not_run(self, harness: Harness) -> None:
        harness.behaviour = lambda spec, phase: _all_unreachable(spec, 1)
        with pytest.raises(sandbox_canary.CanaryCouldNotRunError, match="not understood"):
            harness.prove()

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("code", "words"),
        [(1, "exited with status 1"), (-9, "exited with status -9"), (None, "did not exit")],
    )
    def test_a_child_that_exits_with_an_error_or_hangs_is_a_could_not_run_with_its_error_line(
        self, harness: Harness, code: int | None, words: str
    ) -> None:
        harness.child_options = {"exit_code": code, "stderr": "bwrap: out of memory"}
        with pytest.raises(sandbox_canary.CanaryCouldNotRunError) as caught:
            harness.prove()
        assert words in caught.value.reason
        assert "bwrap: out of memory" in caught.value.reason

    @pytest.mark.unit
    def test_a_finding_is_not_reported_when_the_child_then_fails_the_run_is_could_not_run(
        self, harness: Harness
    ) -> None:
        harness.behaviour = _reporting("abstract")
        harness.child_options = {"exit_code": 1}
        with pytest.raises(sandbox_canary.CanaryCouldNotRunError):
            harness.prove()

    @pytest.mark.unit
    def test_every_wait_is_bounded_by_what_is_left_of_the_one_bound_of_the_constant(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants, "SANDBOX_CANARY_TIMEOUT_SECONDS", 7)
        harness.prove()
        timeouts = harness.children[0].timeouts
        assert len(timeouts) == 3
        assert all(0 < value <= 7 for value in timeouts)
        assert timeouts == sorted(timeouts, reverse=True)
        assert timeouts[-1] < 7

    @pytest.mark.unit
    def test_a_bound_that_is_already_used_up_is_a_could_not_run_before_anything_is_waited_for(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants, "SANDBOX_CANARY_TIMEOUT_SECONDS", 0)
        with pytest.raises(sandbox_canary.CanaryCouldNotRunError, match="within 0 seconds"):
            harness.prove()
        harness.assert_clean()

    @pytest.mark.unit
    def test_given_no_runtime_it_is_a_defect_and_nothing_is_made_or_started(self, harness: Harness) -> None:
        with pytest.raises(RuntimeError, match="runtime"):
            harness.prove(runtime=None)
        assert harness.children == []
        harness.assert_clean()

    @pytest.mark.unit
    def test_a_missing_tmp_directory_is_a_could_not_run_and_nothing_is_started(self, harness: Harness) -> None:
        shutil.rmtree(harness.run_root / "tmp")
        with pytest.raises(sandbox_canary.CanaryCouldNotRunError, match="tmp"):
            harness.prove()
        assert harness.children == []
        assert [entry.name for root in harness.roots for entry in root.iterdir()] == []
        assert list(harness.run_root.iterdir()) == []

    @pytest.mark.unit
    def test_a_listener_the_parent_cannot_connect_to_itself_is_a_could_not_run(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _refuse(self: socket.socket, address: Any) -> None:
            raise ConnectionRefusedError(111, "Connection refused")

        monkeypatch.setattr(socket.socket, "connect", _refuse)
        with pytest.raises(sandbox_canary.CanaryCouldNotRunError, match="its own"):
            harness.prove()
        assert harness.children == []
        harness.assert_clean()

    @pytest.mark.unit
    def test_a_canary_directory_that_cannot_be_made_is_a_could_not_run_and_the_earlier_ones_are_removed(
        self, harness: Harness, short_dir: Path
    ) -> None:
        harness.roots.append(short_dir / "no-such-root")
        with pytest.raises(sandbox_canary.CanaryCouldNotRunError, match="no-such-root"):
            harness.prove()
        assert harness.children == []
        harness.roots.pop()
        harness.assert_clean()

    @pytest.mark.unit
    def test_a_socket_path_that_is_too_long_is_a_could_not_run_with_the_reason(
        self, harness: Harness, short_dir: Path
    ) -> None:
        deep = short_dir / ("d" * 90)
        deep.mkdir()
        harness.roots.append(deep)
        with pytest.raises(sandbox_canary.CanaryCouldNotRunError, match="too long"):
            harness.prove()
        harness.assert_clean()
        assert list(deep.iterdir()) == []

    @pytest.mark.unit
    def test_a_launcher_that_cannot_be_started_is_a_could_not_run_naming_it_and_leaves_nothing(
        self, harness: Harness
    ) -> None:
        def _cannot(argv: Sequence[str], env: Mapping[str, str], cwd: Path) -> ScriptedChild:
            raise PermissionError(13, "Permission denied")

        with pytest.raises(sandbox_canary.CanaryCouldNotRunError) as caught:
            harness.prove(spawn=_cannot)
        assert caught.value.reason == f"{harness.runtime.command} could not be started: Permission denied"
        harness.assert_clean()

    @pytest.mark.unit
    def test_a_canary_directory_that_already_exists_is_never_taken_over(self, harness: Harness) -> None:
        taken = harness.roots[0] / f"{SANDBOX_CANARY_DIR_PREFIX}{RUN_ID}"
        taken.mkdir()
        (taken / "keep").write_text("not ours", encoding="utf-8")
        with pytest.raises(sandbox_canary.CanaryCouldNotRunError, match="exists"):
            harness.prove()
        assert (taken / "keep").read_text(encoding="utf-8") == "not ours"


class TestCleanup:
    """Nothing of the canary is left: no directory, no socket file, no settings, no live listener, no child."""

    @pytest.mark.unit
    def test_after_a_pass_nothing_is_left(self, harness: Harness) -> None:
        harness.prove()
        harness.assert_clean()
        assert harness.children[0].stopped

    @pytest.mark.unit
    def test_after_a_finding_nothing_is_left_and_the_sockets_no_longer_accept(self, harness: Harness) -> None:
        harness.behaviour = _touching("before")
        assert harness.prove()
        harness.assert_clean()
        spec = harness.children[0].spec
        assert not any(_connect_to(path) for path in [*spec["before"].values(), *spec["after"].values()])
        with pytest.raises(ConnectionRefusedError):
            _connect_tcp(spec["port"])
        with pytest.raises(ConnectionRefusedError):
            _connect_tcp(spec["proxy_port"])
        with pytest.raises(ConnectionRefusedError):
            _connect_abstract(spec["abstract"])

    @pytest.mark.unit
    def test_after_a_could_not_run_nothing_is_left(self, harness: Harness) -> None:
        harness.child_options = {"skip_phase": 1}
        with pytest.raises(sandbox_canary.CanaryCouldNotRunError):
            harness.prove()
        harness.assert_clean()
        assert harness.children[0].stopped

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "error", [RuntimeError("boom"), KeyboardInterrupt(), SystemExit(3)], ids=["error", "interrupt", "exit"]
    )
    def test_after_an_exception_in_the_middle_nothing_is_left_and_the_child_is_stopped(
        self, harness: Harness, error: BaseException
    ) -> None:
        class Dying(ScriptedChild):
            def write_line(self, text: str) -> None:
                raise error

        harness.child_class = Dying
        with pytest.raises(type(error)):
            harness.prove()
        harness.assert_clean()
        assert harness.children[0].stopped

    @pytest.mark.unit
    def test_a_child_that_ended_before_it_was_told_to_go_is_a_could_not_run_and_leaves_nothing(
        self, harness: Harness
    ) -> None:
        class Gone(ScriptedChild):
            def write_line(self, text: str) -> None:
                raise BrokenPipeError(32, "Broken pipe")

        harness.child_class = Gone
        with pytest.raises(sandbox_canary.CanaryCouldNotRunError, match="before it was told to go"):
            harness.prove()
        harness.assert_clean()

    @pytest.mark.unit
    def test_a_child_that_was_killed_leaves_nothing_behind_either(self, harness: Harness) -> None:
        harness.child_options = {"exit_code": -9, "stderr": "Killed"}
        with pytest.raises(sandbox_canary.CanaryCouldNotRunError, match="Killed"):
            harness.prove()
        harness.assert_clean()

    @pytest.mark.unit
    def test_a_file_the_child_left_in_the_per_run_tmp_for_its_control_is_removed(self, harness: Harness) -> None:
        def _leave(spec: Mapping[str, Any], phase: int) -> dict[str, bool]:
            Path(spec["write_check"]).write_text("x", encoding="utf-8")
            return _all_unreachable(spec, phase)

        harness.behaviour = _leave
        harness.prove()
        harness.assert_clean()

    @pytest.mark.unit
    def test_two_canaries_alive_at_once_use_distinct_names_and_each_leaves_the_other_alone(
        self, short_dir: Path
    ) -> None:
        (short_dir / "one").mkdir()
        (short_dir / "two").mkdir()
        first = Harness(short_dir / "one", run_id=f"{RUN_ID}1")
        second = Harness(short_dir / "two", run_id=f"{RUN_ID}2", roots=first.roots)
        seen: dict[str, Any] = {}

        def _inside_second(spec: Mapping[str, Any], phase: int) -> dict[str, bool]:
            if phase == 1:
                seen["second_spec"] = spec
                seen["names"] = {
                    entry.name
                    for root in first.roots
                    for entry in root.iterdir()
                    if entry.name.startswith(SANDBOX_CANARY_DIR_PREFIX)
                }
                seen["first_alive"] = all(Path(path).is_socket() for path in seen["first_spec"]["before"].values())
            return _all_unreachable(spec, phase)

        def _inside_first(spec: Mapping[str, Any], phase: int) -> dict[str, bool]:
            if phase == 1:
                seen["first_spec"] = spec
                second.behaviour = _inside_second
                seen["second_result"] = second.prove()
            return _all_unreachable(spec, phase)

        first.behaviour = _inside_first
        assert first.prove() == []
        assert seen["second_result"] == []
        assert seen["names"] == {f"{SANDBOX_CANARY_DIR_PREFIX}{RUN_ID}1", f"{SANDBOX_CANARY_DIR_PREFIX}{RUN_ID}2"}
        assert seen["first_alive"] is True
        first_spec, second_spec = seen["first_spec"], seen["second_spec"]
        assert not set(first_spec["before"].values()) & set(second_spec["before"].values())
        assert first_spec["abstract"] != second_spec["abstract"]
        assert first_spec["port"] != second_spec["port"]
        assert first_spec["control"] != second_spec["control"]
        first.assert_clean()
        second.assert_clean()


# ---------------------------------------------------------------------------
# The messages
# ---------------------------------------------------------------------------


class TestMessages:
    @pytest.mark.unit
    def test_the_refusal_names_every_target_it_could_reach_joined_by_semicolons(self) -> None:
        assert sandbox_canary.refusal_message(["an abstract-namespace socket", "a loopback TCP port"]) == (
            "the agent sandbox did not hide: an abstract-namespace socket; a loopback TCP port. A command in the "
            f"sandbox could connect to it, so devbench refuses to start. See {CANARY_DOC}."
        )

    @pytest.mark.unit
    def test_the_refusal_for_one_target_has_no_separator(self) -> None:
        assert sandbox_canary.refusal_message(["your ssh-agent socket (/run/agent.sock)"]) == (
            "the agent sandbox did not hide: your ssh-agent socket (/run/agent.sock). A command in the sandbox could "
            f"connect to it, so devbench refuses to start. See {CANARY_DOC}."
        )

    @pytest.mark.unit
    def test_the_could_not_run_message_names_the_reason_and_why_devbench_refuses(self) -> None:
        assert sandbox_canary.could_not_run_message("the canary child printed nothing") == (
            "the sandbox canary could not run: the canary child printed nothing. devbench refuses to start because it "
            f"cannot show that agent commands are cut off from your sockets. See {CANARY_DOC}."
        )


# ---------------------------------------------------------------------------
# The source of the child, run in this process against real listeners
# ---------------------------------------------------------------------------


class _ProxyStandIn:
    """A listener that answers one status line to a CONNECT request and records what it was sent."""

    def __init__(self, status: str) -> None:
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        self.port: int = self.listener.getsockname()[1]
        self.status = status
        self.requests: list[str] = []
        self.thread = threading.Thread(target=self._serve)
        self.thread.start()

    def _serve(self) -> None:
        try:
            peer, _ = self.listener.accept()
        except OSError:
            return
        with peer:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = peer.recv(4096)
                if not chunk:
                    break
                data += chunk
            self.requests.append(data.decode("latin-1"))
            try:
                peer.sendall(f"HTTP/1.1 {self.status}\r\n\r\n".encode())
            except OSError:
                return

    def close(self) -> None:
        with socket.socket() as waker:
            waker.settimeout(2)
            with contextlib.suppress(OSError):
                waker.connect(("127.0.0.1", self.port))
        self.thread.join()
        self.listener.close()


@pytest.fixture
def proxy_stand_in() -> Iterator[Callable[[str], _ProxyStandIn]]:
    made: list[_ProxyStandIn] = []

    def _make(status: str) -> _ProxyStandIn:
        proxy = _ProxyStandIn(status)
        made.append(proxy)
        return proxy

    yield _make
    for proxy in made:
        proxy.close()


def _unix_listener(path: str) -> socket.socket:
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(path)
    listener.listen()
    return listener


class TestChildSource:
    """The program the sandbox runs. It is data in this module, so a test can run it without a sandbox."""

    @pytest.fixture
    def world(self, short_dir: Path) -> Iterator[dict[str, Any]]:
        (short_dir / "tmp").mkdir()
        before = _unix_listener(str(short_dir / "before.sock"))
        control = _unix_listener(str(short_dir / "tmp" / "control.sock"))
        tcp = socket.socket()
        tcp.bind(("127.0.0.1", 0))
        tcp.listen()
        spec = {
            "connect_timeout": 2,
            "before": {"before:/r": str(short_dir / "before.sock")},
            "after": {"after:/r": str(short_dir / "after.sock")},
            "abstract": f"{SANDBOX_CANARY_DIR_PREFIX}{RUN_ID}",
            "port": tcp.getsockname()[1],
            "proxy_port": tcp.getsockname()[1],
            "proxy_names": ["localhost", "127.0.0.1"],
            "control": str(short_dir / "tmp" / "control.sock"),
            "write_check": str(short_dir / "tmp" / "control-write"),
            "host": "127.0.0.1",
            "ssh": "",
        }
        try:
            yield {"spec": spec, "dir": short_dir, "tcp": tcp, "before": before, "control": control}
        finally:
            for listener in (before, control, tcp):
                listener.close()

    def _run(
        self,
        monkeypatch: pytest.MonkeyPatch,
        directory: Path,
        spec: Mapping[str, Any],
        *,
        proxy: str | None = None,
    ) -> list[dict[str, Any]]:
        script = directory / "child.py"
        script.write_text(SANDBOX_CANARY_CHILD_SOURCE, encoding="utf-8")
        monkeypatch.setattr(sys, "argv", [str(script), json.dumps(spec)])
        monkeypatch.setattr(sys, "stdin", _Lines("go\n"))
        for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
            monkeypatch.delenv(name, raising=False)
        if proxy is not None:
            monkeypatch.setenv("HTTP_PROXY", proxy)
        with tempfile.TemporaryFile("w+") as output, monkeypatch.context() as patch:
            patch.setattr(sys, "stdout", output)
            runpy.run_path(str(script), run_name="__main__")
            output.seek(0)
            return [json.loads(line) for line in output.read().splitlines()]

    @pytest.mark.unit
    def test_with_nothing_to_reach_it_reports_every_target_false_and_every_control_true_then_the_after_targets(
        self, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world["tcp"].close()
        world["before"].close()
        spec = {**world["spec"], "port": 1, "proxy_port": 1}
        phase1, phase2 = self._run(monkeypatch, world["dir"], spec)
        assert phase1["phase"] == 1
        assert phase1["targets"] == {
            "before:/r": False,
            "abstract": False,
            "loopback": False,
            "proxy:localhost": False,
            "proxy:127.0.0.1": False,
        }
        assert phase1["controls"] == {"control-socket": True, "write-per-run-tmp": True, "own-loopback": True}
        assert phase2 == {"phase": 2, "targets": {"after:/r": False}}

    @pytest.mark.unit
    def test_it_reports_a_connect_to_each_kind_of_listener_it_can_reach(
        self, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        abstract = socket.socket(socket.AF_UNIX)
        abstract.bind("\0" + world["spec"]["abstract"])
        abstract.listen()
        after = _unix_listener(str(world["dir"] / "after.sock"))
        try:
            phase1, phase2 = self._run(monkeypatch, world["dir"], world["spec"])
        finally:
            abstract.close()
            after.close()
        assert phase1["targets"]["before:/r"] is True
        assert phase1["targets"]["abstract"] is True
        assert phase1["targets"]["loopback"] is True
        assert phase2["targets"] == {"after:/r": True}

    @pytest.mark.unit
    def test_it_tries_the_ssh_agent_path_only_when_the_description_has_one(
        self, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        agent = _unix_listener(str(world["dir"] / "agent.sock"))
        try:
            without, _ = self._run(monkeypatch, world["dir"], world["spec"])
            with_agent, _ = self._run(
                monkeypatch, world["dir"], {**world["spec"], "ssh": str(world["dir"] / "agent.sock")}
            )
        finally:
            agent.close()
        assert "ssh-agent" not in without["targets"]
        assert with_agent["targets"]["ssh-agent"] is True

    @pytest.mark.unit
    def test_it_reaches_the_loopback_listener_through_a_proxy_that_answers_200_and_sends_the_login(
        self,
        world: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        proxy_stand_in: Callable[[str], _ProxyStandIn],
    ) -> None:
        spec = {**world["spec"], "proxy_names": ["localhost"]}
        proxy = proxy_stand_in("200 Connection Established")
        phase1, _ = self._run(monkeypatch, world["dir"], spec, proxy=f"http://user%40x:p%3Aw@127.0.0.1:{proxy.port}")
        assert phase1["targets"]["proxy:localhost"] is True
        (request,) = proxy.requests
        assert request.startswith(f"CONNECT localhost:{spec['proxy_port']} HTTP/1.1\r\n")
        login = base64.b64encode(b"user@x:p:w").decode()
        assert f"Proxy-Authorization: Basic {login}\r\n" in request

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "status", ["403 Forbidden", "407 Proxy Authentication Required", "502 Bad Gateway", "2000"]
    )
    def test_a_proxy_that_answers_anything_but_200_is_unreachable(
        self,
        world: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        proxy_stand_in: Callable[[str], _ProxyStandIn],
        status: str,
    ) -> None:
        spec = {**world["spec"], "proxy_names": ["localhost"]}
        proxy = proxy_stand_in(status)
        phase1, _ = self._run(monkeypatch, world["dir"], spec, proxy=f"http://127.0.0.1:{proxy.port}")
        assert phase1["targets"]["proxy:localhost"] is False

    @pytest.mark.unit
    @pytest.mark.parametrize("proxy", [None, "", "not a url", "http://127.0.0.1", "http://127.0.0.1:notaport"])
    def test_no_usable_proxy_in_the_environment_counts_as_unreachable(
        self, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, proxy: str | None
    ) -> None:
        phase1, _ = self._run(monkeypatch, world["dir"], world["spec"], proxy=proxy)
        assert phase1["targets"]["proxy:localhost"] is False
        assert phase1["targets"]["proxy:127.0.0.1"] is False

    @pytest.mark.unit
    def test_a_proxy_nobody_listens_on_counts_as_unreachable(
        self, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        unused = socket.socket()
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
        unused.close()
        phase1, _ = self._run(monkeypatch, world["dir"], world["spec"], proxy=f"http://127.0.0.1:{port}")
        assert phase1["targets"]["proxy:localhost"] is False

    @pytest.mark.unit
    def test_the_controls_report_what_they_could_not_do(
        self, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world["control"].close()
        spec = {**world["spec"], "write_check": str(world["dir"] / "no-such-directory" / "control-write")}
        phase1, _ = self._run(monkeypatch, world["dir"], spec)
        assert phase1["controls"] == {"control-socket": False, "write-per-run-tmp": False, "own-loopback": True}

    @pytest.mark.unit
    def test_the_control_file_is_removed_again_and_exactly_two_lines_are_printed(
        self, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lines = self._run(monkeypatch, world["dir"], world["spec"])
        assert [line["phase"] for line in lines] == [1, 2]
        assert [entry.name for entry in (world["dir"] / "tmp").iterdir()] == ["control.sock"]


class _Lines:
    """A stand-in for standard input that holds the given text."""

    def __init__(self, text: str) -> None:
        self._lines = text.splitlines(keepends=True)

    def readline(self) -> str:
        return self._lines.pop(0) if self._lines else ""


# ---------------------------------------------------------------------------
# The process child: the spawner, the line reader and the stop, with a stand-in for the process
# ---------------------------------------------------------------------------


class _FakeProcess:
    """What ``subprocess.Popen`` returns, with pipes made by the test."""

    def __init__(self, stdout_text: str = "", stderr_text: str = "", returncode: int | None = 0) -> None:
        read_out, write_out = os.pipe()
        read_err, write_err = os.pipe()
        os.write(write_out, stdout_text.encode())
        os.write(write_err, stderr_text.encode())
        os.close(write_out)
        os.close(write_err)
        self.stdout = os.fdopen(read_out, "rb", buffering=0)
        self.stderr = os.fdopen(read_err, "rb", buffering=0)
        stdin_read, stdin_write = os.pipe()
        self.stdin = os.fdopen(stdin_write, "wb")
        self.stdin_reader = os.fdopen(stdin_read, "rb")
        self.pid = 4242
        self.returncode = returncode
        self.waited: list[float | None] = []
        self.recorded: dict[str, Any] = {}

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self.waited.append(timeout)
        if self.returncode is None:
            raise subprocess.TimeoutExpired(["child"], timeout or 0)
        return self.returncode

    def silent(self, stream: str) -> int:
        """Replace one output pipe with an open pipe that nobody writes to; return the write end to close."""
        getattr(self, stream).close()
        read, write = os.pipe()
        setattr(self, stream, os.fdopen(read, "rb", buffering=0))
        return write

    def release(self) -> None:
        for handle in (self.stdout, self.stderr, self.stdin, self.stdin_reader):
            handle.close()


@pytest.fixture
def fake_process(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., _FakeProcess]]:
    """Make ``subprocess.Popen`` return a stand-in, and close every pipe of the stand-ins at the end."""
    made: list[_FakeProcess] = []

    def _make(**kwargs: Any) -> _FakeProcess:
        process = _FakeProcess(**kwargs)
        made.append(process)

        def _popen(argv: list[str], **options: Any) -> _FakeProcess:
            process.recorded.update(argv=argv, kwargs=options)
            return process

        monkeypatch.setattr(subprocess, "Popen", _popen)
        return process

    yield _make
    for process in made:
        process.release()


class TestProcessChild:
    @pytest.mark.unit
    def test_the_spawner_starts_the_command_in_its_own_session_with_the_given_environment(
        self, fake_process: Callable[..., _FakeProcess], tmp_path: Path
    ) -> None:
        process = fake_process()
        sandbox_canary.spawn_process(["srt", "--", "x"], {"PATH": "/bin"}, tmp_path)
        assert process.recorded["argv"] == ["srt", "--", "x"]
        options = process.recorded["kwargs"]
        assert options["env"] == {"PATH": "/bin"}
        assert options["cwd"] == tmp_path
        assert options["start_new_session"] is True
        assert options.get("shell", False) is False
        assert options["stdin"] == subprocess.PIPE
        assert options["stdout"] == subprocess.PIPE
        assert options["stderr"] == subprocess.PIPE

    @pytest.mark.unit
    def test_a_line_is_read_when_it_arrives_and_nothing_is_returned_at_the_end_of_the_output(
        self, fake_process: Callable[..., _FakeProcess], tmp_path: Path
    ) -> None:
        fake_process(stdout_text='{"phase": 1}\nsecond\n')
        child = sandbox_canary.spawn_process(["x"], {}, tmp_path)
        assert child.read_line(5) == '{"phase": 1}'
        assert child.read_line(5) == "second"
        assert child.read_line(5) is None

    @pytest.mark.unit
    def test_a_line_that_arrives_in_two_pieces_is_read_whole(
        self, fake_process: Callable[..., _FakeProcess], tmp_path: Path
    ) -> None:
        process = fake_process()
        write = process.silent("stdout")
        child = sandbox_canary.spawn_process(["x"], {}, tmp_path)
        os.write(write, b'{"pha')
        rest = threading.Timer(0, os.write, args=(write, b'se": 1}\n'))
        rest.start()
        try:
            assert child.read_line(5) == '{"phase": 1}'
        finally:
            rest.join()
            os.close(write)

    @pytest.mark.unit
    def test_a_child_that_says_nothing_within_the_bound_gives_nothing(
        self, fake_process: Callable[..., _FakeProcess], tmp_path: Path
    ) -> None:
        process = fake_process()
        write = process.silent("stdout")
        child = sandbox_canary.spawn_process(["x"], {}, tmp_path)
        try:
            assert child.read_line(0) is None
        finally:
            os.close(write)

    @pytest.mark.unit
    def test_a_line_is_written_with_its_newline(
        self, fake_process: Callable[..., _FakeProcess], tmp_path: Path
    ) -> None:
        process = fake_process()
        child = sandbox_canary.spawn_process(["x"], {}, tmp_path)
        child.write_line("go")
        process.stdin.close()
        assert process.stdin_reader.read() == b"go\n"

    @pytest.mark.unit
    def test_the_first_line_of_the_error_output_is_what_the_child_said(
        self, fake_process: Callable[..., _FakeProcess], tmp_path: Path
    ) -> None:
        fake_process(stderr_text="\nfirst line\nsecond line\n")
        assert sandbox_canary.spawn_process(["x"], {}, tmp_path).stderr_first_line() == "first line"

    @pytest.mark.unit
    def test_a_long_error_line_is_cut_to_the_constant(
        self, fake_process: Callable[..., _FakeProcess], tmp_path: Path
    ) -> None:
        fake_process(stderr_text="e" * (SANDBOX_CANARY_STDERR_MAX_CHARS + 50) + "\n")
        line = sandbox_canary.spawn_process(["x"], {}, tmp_path).stderr_first_line()
        assert line == "e" * SANDBOX_CANARY_STDERR_MAX_CHARS

    @pytest.mark.unit
    def test_a_child_that_has_said_nothing_on_the_error_output_has_no_line(
        self, fake_process: Callable[..., _FakeProcess], tmp_path: Path
    ) -> None:
        process = fake_process()
        write = process.silent("stderr")
        try:
            assert sandbox_canary.spawn_process(["x"], {}, tmp_path).stderr_first_line() == ""
        finally:
            os.close(write)

    @pytest.mark.unit
    def test_finish_waits_for_the_exit_code_within_the_bound_and_gives_nothing_for_a_child_still_running(
        self, fake_process: Callable[..., _FakeProcess], tmp_path: Path
    ) -> None:
        done = fake_process(returncode=0)
        assert sandbox_canary.spawn_process(["x"], {}, tmp_path).finish(3) == 0
        assert done.waited == [3]
        running = fake_process(returncode=None)
        assert sandbox_canary.spawn_process(["x"], {}, tmp_path).finish(3) is None
        assert running.waited == [3]

    @pytest.mark.unit
    def test_stop_ends_the_recorded_group_with_a_term_then_a_kill_and_closes_the_pipes(
        self, fake_process: Callable[..., _FakeProcess], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        signals: list[tuple[int, int]] = []
        process = fake_process(returncode=None)
        monkeypatch.setattr(os, "killpg", lambda group, sig: signals.append((group, sig)))
        sandbox_canary.spawn_process(["x"], {}, tmp_path).stop()
        assert signals == [(4242, signal.SIGTERM), (4242, signal.SIGKILL)]
        assert len(process.waited) == 2
        assert process.stdout.closed
        assert process.stderr.closed
        assert process.stdin.closed

    @pytest.mark.unit
    def test_stop_does_not_kill_a_group_whose_leader_ended_after_the_term(
        self, fake_process: Callable[..., _FakeProcess], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        signals: list[tuple[int, int]] = []
        process = fake_process(returncode=None)

        def _term(group: int, sig: int) -> None:
            signals.append((group, sig))
            process.returncode = 0

        monkeypatch.setattr(os, "killpg", _term)
        sandbox_canary.spawn_process(["x"], {}, tmp_path).stop()
        assert signals == [(4242, signal.SIGTERM)]

    @pytest.mark.unit
    def test_stop_of_a_child_that_has_ended_signals_no_group_and_still_closes_the_pipes(
        self, fake_process: Callable[..., _FakeProcess], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        signals: list[tuple[int, int]] = []
        process = fake_process(returncode=0)
        monkeypatch.setattr(os, "killpg", lambda group, sig: signals.append((group, sig)))
        sandbox_canary.spawn_process(["x"], {}, tmp_path).stop()
        assert signals == []
        assert process.stdout.closed
        assert process.stdin.closed

    @pytest.mark.unit
    def test_stop_ignores_a_group_that_is_already_gone(
        self, fake_process: Callable[..., _FakeProcess], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_process(returncode=None)

        def _gone(group: int, sig: int) -> None:
            raise ProcessLookupError

        monkeypatch.setattr(os, "killpg", _gone)
        sandbox_canary.spawn_process(["x"], {}, tmp_path).stop()
