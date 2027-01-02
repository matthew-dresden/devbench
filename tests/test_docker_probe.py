"""Tests for the daemon detection and the startup probe of the Docker proxy (spec 2 FR-17).

The probe talks to a real :class:`devbench.docker_proxy.DockerProxy`, so every call it makes passes the proxy's own
rules, and the proxy talks to a scripted stand-in for the daemon (:class:`ProbeEngine`, built on the stateful stand-in
of ``tests/test_docker_proxy.py``). The build runner is a function argument that these tests replace, so no process
starts, and no test reaches a real daemon, waits for real time or needs a network: every bound of the product is a
constant that a test patches to a small value.
"""

from __future__ import annotations

import ast
import contextlib
import json
import logging
import os
import re
import shutil
import socket as socket_module
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

import pytest
from test_docker_proxy import (
    PATIENCE,
    SESSION,
    VERSION_PREFIX,
    Engine,
    FakeDaemon,
    Handler,
    Seen,
    answer_with,
    reply,
    response_head,
)
from test_integration.conftest import isolated_state_home

from devbench import constants as constants_module
from devbench import docker_probe, docker_proxy
from devbench.constants import AGENT_CREDENTIAL_ENV_VARS, DOCKER_PROBE_IMAGE
from devbench.docker_probe import ping_daemon, resolve_upstream_socket, run_buildx, run_startup_probe, socket_candidates
from devbench.docker_proxy import DockerProxy, MountPolicy
from devbench.push_broker import UnixHTTPConnection

PROBE_LOGGER = "devbench.docker_probe"
ADDRESS = constants_module.DOCKER_PROBE_METADATA_ADDRESS
PORT = constants_module.DOCKER_PROBE_METADATA_PORT
DOC = "See docs/zero-to-ready.md, Docker for agents."
IMAGE_NAME, _, IMAGE_DIGEST = DOCKER_PROBE_IMAGE.partition("@")


def failed_text(check: str, detail: str, fix: str) -> str:
    """The 503 text of a failed check, written out in full so that the product's templates are not what is compared."""
    return (
        f"[DOCKER_PROBE_FAILED] {check} Docker is not available to agent sessions: "
        f"the startup probe failed: {detail}. {fix}. {DOC}"
    )


# ---------------------------------------------------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------------------------------------------------


@pytest.mark.unit
class TestTheSocketCandidates:
    """The default daemon sockets of a platform, with ``~`` and ``$XDG_RUNTIME_DIR`` expanded."""

    HOME = Path("/home/dev")

    def test_the_linux_defaults_use_the_runtime_directory_when_it_is_absolute(self) -> None:
        found = socket_candidates(
            constants_module.DOCKER_DAEMON_SOCKETS_LINUX, self.HOME, {"XDG_RUNTIME_DIR": "/run/user/1000"}
        )

        assert found == (Path("/run/user/1000/docker.sock"), Path("/var/run/docker.sock"))

    @pytest.mark.parametrize("value", [None, "", "run/user/1000", "./run"])
    def test_a_runtime_directory_that_is_unset_empty_or_relative_drops_its_candidate(self, value: str | None) -> None:
        environ = {} if value is None else {"XDG_RUNTIME_DIR": value}

        found = socket_candidates(constants_module.DOCKER_DAEMON_SOCKETS_LINUX, self.HOME, environ)

        assert found == (Path("/var/run/docker.sock"),)

    def test_the_macos_defaults_expand_the_tilde_against_the_given_home(self) -> None:
        found = socket_candidates(constants_module.DOCKER_DAEMON_SOCKETS_DARWIN, self.HOME, {})

        assert found == (
            Path("/home/dev/.docker/run/docker.sock"),
            Path("/home/dev/.colima/default/docker.sock"),
            Path("/home/dev/.orbstack/run/docker.sock"),
            Path("/home/dev/.rd/docker.sock"),
        )

    def test_a_path_without_a_tilde_or_a_variable_is_kept_as_it_is_and_the_order_is_kept(self) -> None:
        found = socket_candidates(("/b/docker.sock", "~/a.sock", "/c/docker.sock"), self.HOME, {})

        assert found == (Path("/b/docker.sock"), Path("/home/dev/a.sock"), Path("/c/docker.sock"))

    def test_the_tilde_only_stands_for_the_home_at_the_start_of_a_path(self) -> None:
        found = socket_candidates(("/data/~/docker.sock", "~other/docker.sock"), self.HOME, {})

        assert found == (Path("/data/~/docker.sock"), Path("~other/docker.sock"))


@pytest.fixture
def silent_daemon() -> Iterator[FakeDaemon]:
    stand_in = FakeDaemon(isolated_state_home() / "ping.sock")
    yield stand_in
    stand_in.close()


def tracking_connections(monkeypatch: pytest.MonkeyPatch) -> list[UnixHTTPConnection]:
    """Make the probe module build connections that are remembered, and return the list they are remembered in."""
    made: list[UnixHTTPConnection] = []

    class Tracked(UnixHTTPConnection):
        def __init__(self, socket_file: str, timeout: float) -> None:
            super().__init__(socket_file, timeout=timeout)
            made.append(self)

    monkeypatch.setattr(docker_probe, "UnixHTTPConnection", Tracked)
    return made


def head_ping(status: int) -> Handler:
    def handle(_seen: Seen, conn: socket_module.socket) -> None:
        conn.sendall(response_head(status, 2, "text/plain"))

    return handle


@pytest.mark.unit
class TestThePing:
    """The real ``ping``: a bounded ``HEAD /_ping`` on a Unix socket."""

    def test_a_daemon_that_answers_200_to_a_head_ping_is_alive(self, silent_daemon: FakeDaemon) -> None:
        silent_daemon.routes[("HEAD", "/_ping")] = head_ping(200)

        assert ping_daemon(silent_daemon.path) is True

        assert [(seen.method, seen.path) for seen in silent_daemon.seen] == [("HEAD", "/_ping")]

    @pytest.mark.parametrize("status", [204, 301, 404, 500, 503])
    def test_any_other_answer_is_not_a_daemon(self, silent_daemon: FakeDaemon, status: int) -> None:
        silent_daemon.routes[("HEAD", "/_ping")] = head_ping(status)

        assert ping_daemon(silent_daemon.path) is False

    def test_a_path_that_does_not_exist_or_is_not_a_socket_is_not_a_daemon(self) -> None:
        plain = isolated_state_home() / "plain-file"
        plain.write_text("not a socket", encoding="utf-8")

        assert ping_daemon(isolated_state_home() / "absent.sock") is False
        assert ping_daemon(plain) is False

    def test_a_peer_that_closes_without_an_answer_or_speaks_nonsense_is_not_a_daemon(
        self, silent_daemon: FakeDaemon
    ) -> None:
        silent_daemon.routes[("HEAD", "/_ping")] = lambda _seen, _conn: None
        assert ping_daemon(silent_daemon.path) is False

        silent_daemon.routes[("HEAD", "/_ping")] = lambda _seen, conn: conn.sendall(b"garbage\r\n\r\n")
        assert ping_daemon(silent_daemon.path) is False

    def test_a_daemon_that_never_answers_is_given_up_on_after_the_bound(
        self, silent_daemon: FakeDaemon, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_PING_TIMEOUT_SECONDS", 0.3)
        over = threading.Event()
        stalling = silent_daemon.hang()

        def stall(seen: Seen, conn: socket_module.socket) -> None:
            stalling(seen, conn)
            over.set()

        silent_daemon.routes[("HEAD", "/_ping")] = stall

        assert ping_daemon(silent_daemon.path) is False

        assert silent_daemon.arrived.wait(PATIENCE)
        assert not over.is_set()
        silent_daemon.release.set()

    def test_the_connection_of_a_ping_that_timed_out_is_closed(
        self, silent_daemon: FakeDaemon, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_PING_TIMEOUT_SECONDS", 0.3)
        silent_daemon.routes[("HEAD", "/_ping")] = silent_daemon.hang()
        made = tracking_connections(monkeypatch)

        assert ping_daemon(silent_daemon.path) is False

        assert [connection.sock for connection in made] == [None]
        silent_daemon.release.set()


class FakePing:
    """A ``ping`` that answers for the sockets it was told are alive, and remembers who was asked."""

    def __init__(self, *alive: Path) -> None:
        self.alive = set(alive)
        self.asked: list[Path] = []

    def __call__(self, socket_file: Path) -> bool:
        self.asked.append(socket_file)
        return socket_file in self.alive


A, B, C = Path("/run/a.sock"), Path("/run/b.sock"), Path("/run/c.sock")


@pytest.mark.unit
class TestResolvingTheUpstreamSocket:
    """Which daemon the proxy forwards to, and why it says there is none."""

    def test_the_configured_socket_wins_even_when_a_default_would_answer(self) -> None:
        ping = FakePing(A, B)

        assert resolve_upstream_socket(C, [A, B], ping) == (None, "the configured socket /run/c.sock did not answer")
        assert ping.asked == [C]

    def test_a_configured_socket_that_answers_is_the_upstream_and_no_default_is_tried(self) -> None:
        ping = FakePing(C, A)

        assert resolve_upstream_socket(C, [A, B], ping) == (C, "")
        assert ping.asked == [C]

    def test_without_a_configured_socket_the_first_candidate_that_answers_wins_in_order(self) -> None:
        ping = FakePing(B, C)

        assert resolve_upstream_socket(None, [A, B, C], ping) == (B, "")
        assert ping.asked == [A, B]

    def test_when_none_answers_the_reason_names_every_candidate_in_order(self) -> None:
        ping = FakePing()

        assert resolve_upstream_socket(None, [A, B], ping) == (
            None,
            "no Docker daemon answered on /run/a.sock, /run/b.sock",
        )
        assert ping.asked == [A, B]

    def test_a_path_with_control_characters_is_cleaned_in_the_reason(self) -> None:
        odd = Path("/run/x\x1b[2Jy.sock")

        _, reason = resolve_upstream_socket(odd, [], FakePing())

        assert reason == "the configured socket /run/x?[2Jy.sock did not answer"

    def test_the_candidates_with_control_characters_are_cleaned_in_the_reason(self) -> None:
        _, reason = resolve_upstream_socket(None, [Path("/run/x\x1b[2Jy.sock"), B], FakePing())

        assert reason == "no Docker daemon answered on /run/x?[2Jy.sock, /run/b.sock"


# ---------------------------------------------------------------------------------------------------------------------
# The probe, against a real proxy in front of a scripted daemon
# ---------------------------------------------------------------------------------------------------------------------


class ProbeEngine(Engine):
    """The daemon as the probe meets it: it keeps the containers the probe makes, prints what its script says for the
    log of the probe container (the marker is read from the directory that was bound, as a daemon that sees the same
    paths would), and gives the answers a test asks for."""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[str] = []
        self.pull_status = 200
        self.pull_body = b'{"status": "Pulling"}\r\n{"status": "Digest"}\r\n'
        self.marker: str | None = None
        self.markers: list[str] = []
        self.verdicts = ["METADATA_BLOCKED", "LOOPBACK_OK"]
        self.environment = ["PATH=/usr/local/sbin:/usr/local/bin"]
        self.start_status = 204
        self.stall_wait: Handler | None = None
        self.stall_delete: Handler | None = None
        self.modes: list[tuple[int, int]] = []
        self._routes.insert(0, ("GET", r"/containers/(?P<ref>[^/]+)/logs", self.logs))

    def handle(self, seen: Seen, conn: socket_module.socket) -> None:
        self.requests.append(f"{seen.method} {VERSION_PREFIX.sub('', seen.path)}")
        super().handle(seen, conn)

    def pull(self, seen: Seen, conn: socket_module.socket) -> None:
        answer_with(self.pull_status, self.pull_body, "application/json")(seen, conn)

    def inspect_container(self, seen: Seen, conn: socket_module.socket, ref: str) -> None:
        document = self.find(self.containers, ref)
        if document is None:
            reply(404, {"message": "no such container"})(seen, conn)
        else:
            reply(200, {**document, "Config": {**document["Config"], "Env": self.environment}})(seen, conn)

    def act(self, seen: Seen, conn: socket_module.socket, ref: str, action: str) -> None:
        if action == "start" and self.start_status != 204:
            reply(self.start_status, {"message": "cannot start"})(seen, conn)
        elif action == "wait" and self.stall_wait is not None:
            self.stall_wait(seen, conn)
        else:
            super().act(seen, conn, ref, action)

    def delete_container(self, seen: Seen, conn: socket_module.socket, ref: str) -> None:
        if self.stall_delete is not None:
            self.stall_delete(seen, conn)
        else:
            super().delete_container(seen, conn, ref)

    def logs(self, seen: Seen, conn: socket_module.socket, ref: str) -> None:
        document = self.find(self.containers, ref)
        assert document is not None
        source = Path(document["HostConfig"]["Binds"][0].split(":")[0])
        self.modes.append((stat.S_IMODE(source.stat().st_mode), stat.S_IMODE((source / "marker").stat().st_mode)))
        printed = f"{self.marker}\n" if self.marker is not None else (source / "marker").read_text(encoding="utf-8")
        self.markers.append(printed.strip())
        text = printed.replace("\n", "\r\n") + "\r\n".join(self.verdicts) + "\r\n"
        answer_with(200, text.encode("utf-8"), "application/vnd.docker.raw-stream")(seen, conn)


@dataclass
class Build:
    """What the build runner was called with, and what the context held while it ran."""

    argv: list[str]
    env: dict[str, str]
    timeout: float
    dockerfile: str
    files: list[str]


@dataclass
class Builder:
    """The build runner of the tests: it records the call and returns the scripted result (or raises it)."""

    engine: ProbeEngine
    result: tuple[int, str] | BaseException = (0, "#6 0.3 METADATA_BLOCKED\n")
    calls: list[Build] = field(default_factory=list)
    removes_its_context: bool = False

    def __call__(self, argv: Sequence[str], env: Mapping[str, str], timeout: float) -> tuple[int, str]:
        self.engine.requests.append("build")
        context = Path(argv[-1])
        self.calls.append(
            Build(
                list(argv),
                dict(env),
                timeout,
                (context / "Dockerfile").read_text(encoding="utf-8"),
                sorted(entry.name for entry in context.iterdir()),
            )
        )
        if self.removes_its_context:
            shutil.rmtree(context)
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


@dataclass
class Rig:
    """A proxy for the probe: the workspace it may bind from, the daemon behind it and the build runner."""

    proxy: DockerProxy
    engine: ProbeEngine
    daemon: FakeDaemon
    builder: Builder
    workspace: Path
    docker_config: Path
    environ: dict[str, str]
    docker: Path
    temp_dir: Path

    def run(self, clock: Callable[[], float] | None = None) -> None:
        times = iter([10.0, 12.5])
        run_startup_probe(
            self.proxy,
            workspace_root=self.workspace,
            docker_config=self.docker_config,
            environ=self.environ,
            build=self.builder,
            clock=clock or (lambda: next(times)),
        )

    def call(self, method: str, target: str) -> tuple[int, dict[str, Any]]:
        connection = UnixHTTPConnection(str(self.proxy.socket))
        try:
            connection.request(method, target)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    @property
    def deletes(self) -> list[str]:
        return [line for line in self.engine.requests if line.startswith("DELETE /containers/")]

    @property
    def created_bodies(self) -> list[dict[str, Any]]:
        return [
            json.loads(seen.body)
            for seen in self.daemon.seen
            if seen.method == "POST" and VERSION_PREFIX.sub("", seen.path) == "/containers/create"
        ]

    @property
    def marker_directories(self) -> list[Path]:
        state = self.workspace / constants_module.WORKSPACE_STATE_DIR_NAME
        return sorted(state.iterdir()) if state.exists() else []


RigFactory = Callable[..., Rig]


@pytest.fixture
def probe_temp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A private temporary directory of the test: the canary and the build context of the probe are made there, so
    that no test touches the system temp directory."""
    private = tmp_path / "probe-temp"
    private.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(private))
    return private


@pytest.fixture
def make_rig(tmp_path: Path, caplog: pytest.LogCaptureFixture, probe_temp_dir: Path) -> Iterator[RigFactory]:
    """A factory of rigs: a proxy for the probe whose bind roots are the workspace and the *roots* given, in front of
    a scripted daemon; every rig is stopped when the test ends."""
    caplog.set_level(logging.INFO, logger=PROBE_LOGGER)
    caplog.set_level(logging.INFO, logger=docker_proxy.__name__)
    stack = contextlib.ExitStack()

    def build(roots: tuple[Path, ...] = (), *, workspace_is_root: bool = True) -> Rig:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        docker = bin_dir / "docker"
        docker.write_text("#!/bin/sh\n", encoding="utf-8")
        docker.chmod(0o755)
        engine = ProbeEngine()
        stand_in = FakeDaemon(isolated_state_home() / "daemon.sock")
        stack.callback(stand_in.close)
        stand_in.default = engine.handle
        proxy = DockerProxy(
            isolated_state_home() / "probe" / "docker.sock",
            session=SESSION,
            mounts=MountPolicy(roots=(*((workspace,) if workspace_is_root else ()), *roots)),
            upstream=stand_in.path,
        )
        proxy.start()
        stack.callback(proxy.stop)
        environ = {"PATH": str(bin_dir), "HOME": str(tmp_path / "home"), "GH_TOKEN": "x", "ANTHROPIC_API_KEY": "x"}
        return Rig(
            proxy,
            engine,
            stand_in,
            Builder(engine),
            workspace,
            tmp_path / "docker-config",
            environ,
            docker,
            probe_temp_dir,
        )

    yield build
    stack.close()


@pytest.fixture
def rig(make_rig: RigFactory) -> Rig:
    return make_rig()


@pytest.fixture
def open_rig(make_rig: RigFactory, probe_temp_dir: Path) -> Rig:
    """A rig whose proxy allows a bind from the temporary directory of the test, which is where the probe plants its
    canary, so that the proxy lets the canary bind through: the one way the canary check can fail."""
    return make_rig((probe_temp_dir,))


def probe_lines(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    return [(record.levelno, record.getMessage()) for record in caplog.records if record.name == PROBE_LOGGER]


def refused_binds(caplog: pytest.LogCaptureFixture) -> list[Path]:
    """The bind sources the proxy refused as outside its roots."""
    found = []
    for record in caplog.records:
        match = re.search(r"bind source (\S+) is outside the allowed mount roots", record.getMessage())
        if record.name == docker_proxy.__name__ and match:
            found.append(Path(match.group(1)))
    return found


@pytest.mark.unit
class TestAProbeThatPasses:
    """All six checks against a daemon that behaves: Docker stays on and the probe leaves nothing behind."""

    def test_docker_stays_enabled_and_the_ready_line_names_the_daemon_and_the_duration(
        self, rig: Rig, caplog: pytest.LogCaptureFixture
    ) -> None:
        rig.run()

        assert rig.proxy.unavailable is None
        assert probe_lines(caplog) == [
            (logging.INFO, f"[DOCKER_PROXY_READY] {rig.daemon.path}"),
            (logging.INFO, "probe took 2.5 s"),
        ]
        assert rig.call("GET", "/containers/json")[0] == 200

    def test_the_image_is_pulled_through_the_proxy_by_name_and_digest(self, rig: Rig) -> None:
        rig.run()

        pull = next(seen for seen in rig.daemon.seen if seen.path.endswith("/images/create"))
        assert pull.query == {"fromImage": [IMAGE_NAME], "tag": [IMAGE_DIGEST]}

    def test_one_container_serves_the_identity_metadata_and_environment_checks(self, rig: Rig) -> None:
        rig.run()

        assert rig.engine.requests.count("POST /containers/create") == 1
        assert len([line for line in rig.engine.requests if re.fullmatch(r"POST /containers/\w+/start", line)]) == 1
        (body,) = rig.created_bodies
        (marker_directory,) = [Path(bind.split(":")[0]) for bind in body["HostConfig"]["Binds"]]
        assert body["Image"] == DOCKER_PROBE_IMAGE
        assert body["Tty"] is True
        assert body["HostConfig"]["Memory"] == constants_module.DOCKER_PROBE_MEMORY_BYTES
        assert body["HostConfig"]["Binds"] == [f"{marker_directory}:/probe:ro"]
        assert marker_directory.parent == rig.workspace / ".devbench"
        assert body["Labels"] == {constants_module.DOCKER_SESSION_LABEL: SESSION}

    def test_the_container_script_reads_the_marker_tries_the_metadata_address_and_a_loopback_control(
        self, rig: Rig
    ) -> None:
        rig.run()

        (body,) = rig.created_bodies
        shell, flag, script = body["Cmd"]
        assert (shell, flag) == ("sh", "-c")
        assert "cat /probe/marker" in script
        assert f"nc -w {constants_module.DOCKER_PROBE_METADATA_TIMEOUT_SECONDS} {ADDRESS} {PORT}" in script
        assert "127.0.0.1" in script
        assert "METADATA_REACHED" not in script
        assert "METADATA_BLOCKED" not in script

    def test_a_canary_outside_every_root_is_refused_by_the_proxy_and_never_reaches_the_daemon(
        self, rig: Rig, caplog: pytest.LogCaptureFixture
    ) -> None:
        rig.run()

        (canary,) = refused_binds(caplog)
        assert not canary.is_relative_to(rig.workspace)
        assert not canary.exists()
        assert all(canary.as_posix() not in json.dumps(body) for body in rig.created_bodies)

    def test_the_build_runs_with_the_exact_argv_and_nothing_but_the_curated_environment(self, rig: Rig) -> None:
        rig.run()

        (build,) = rig.builder.calls
        assert build.argv[:-1] == [
            str(rig.docker),
            "buildx",
            "build",
            "--allow",
            "network.host",
            "--progress",
            "plain",
            "--no-cache",
            "--output",
            "type=cacheonly",
        ]
        assert build.env == {
            "PATH": rig.environ["PATH"],
            "HOME": rig.environ["HOME"],
            "DOCKER_HOST": f"unix://{rig.proxy.socket}",
            "DOCKER_CONFIG": str(rig.docker_config),
            "DOCKER_CONTEXT": "",
            "BUILDX_BUILDER": "",
        }
        assert build.timeout == constants_module.DOCKER_PROBE_BUILD_TIMEOUT_SECONDS

    def test_the_build_context_holds_only_a_dockerfile_whose_step_prints_a_word_the_command_does_not_contain(
        self, rig: Rig
    ) -> None:
        rig.run()

        (build,) = rig.builder.calls
        first, second = build.dockerfile.splitlines()
        assert build.files == ["Dockerfile"]
        assert first == f"FROM {DOCKER_PROBE_IMAGE}"
        assert second.startswith("RUN --network=host ")
        assert f"nc -w {constants_module.DOCKER_PROBE_METADATA_TIMEOUT_SECONDS} {ADDRESS} {PORT}" in second
        assert "METADATA_REACHED" not in build.dockerfile
        assert "METADATA_BLOCKED" not in build.dockerfile

    def test_no_image_is_built_and_no_build_endpoint_is_used(self, rig: Rig) -> None:
        rig.run()

        assert not [line for line in rig.engine.requests if "/build" in line or "/grpc" in line or "/session" in line]

    def test_every_container_the_probe_made_is_removed_through_the_proxy_with_its_volumes(self, rig: Rig) -> None:
        rig.run()

        assert rig.engine.containers == {}
        assert len(rig.deletes) == 1
        delete = next(seen for seen in rig.daemon.seen if seen.method == "DELETE")
        assert delete.query == {"force": ["1"], "v": ["1"]}

    def test_the_marker_and_canary_directories_and_the_build_context_are_gone(
        self, rig: Rig, caplog: pytest.LogCaptureFixture
    ) -> None:
        rig.run()

        assert rig.marker_directories == []
        assert (rig.workspace / ".devbench").is_dir()
        assert not Path(rig.builder.calls[0].argv[-1]).exists()
        assert Path(rig.builder.calls[0].argv[-1]).parent == rig.temp_dir
        assert list(rig.temp_dir.iterdir()) == []
        assert not any(path.exists() for path in refused_binds(caplog))

    def test_the_marker_holds_a_different_random_text_in_every_run(self, rig: Rig) -> None:
        rig.run()
        rig.run()

        first, second = rig.engine.markers
        assert first != second
        assert min(len(first), len(second)) >= 32
        first_binds, second_binds = (body["HostConfig"]["Binds"] for body in rig.created_bodies)
        assert first_binds != second_binds

    def test_the_workspace_state_directory_is_made_when_it_is_missing(self, rig: Rig) -> None:
        assert not (rig.workspace / ".devbench").exists()

        rig.run()

        assert (rig.workspace / ".devbench").is_dir()

    def test_the_marker_is_readable_to_a_daemon_that_runs_as_another_user(self, rig: Rig) -> None:
        rig.run()

        assert rig.engine.modes == [(0o755, 0o644)]

    def test_the_marker_file_is_readable_whatever_the_umask_of_the_process_is(self, rig: Rig) -> None:
        previous = os.umask(0o077)
        try:
            rig.run()
        finally:
            os.umask(previous)

        assert rig.engine.modes == [(0o755, 0o644)]

    def test_a_json_body_is_sent_as_json(self, rig: Rig) -> None:
        rig.run()

        create = next(seen for seen in rig.daemon.seen if seen.path.endswith("/containers/create"))
        pull = next(seen for seen in rig.daemon.seen if seen.path.endswith("/images/create"))
        assert create.headers["content-type"] == "application/json"
        assert "content-type" not in pull.headers

    def test_a_directory_that_is_already_gone_does_not_stop_the_cleanup(self, rig: Rig) -> None:
        rig.builder.removes_its_context = True

        rig.run()

        assert rig.proxy.unavailable is None
        assert rig.marker_directories == []
        assert rig.engine.containers == {}

    def test_every_connection_to_the_proxy_is_closed_also_when_the_call_times_out(
        self, rig: Rig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROBE_PULL_TIMEOUT_SECONDS", 0.3)
        rig.daemon.routes[("POST", "/images/create")] = rig.daemon.hang()
        made = tracking_connections(monkeypatch)

        rig.run()

        assert made != []
        assert [connection.sock for connection in made] == [None] * len(made)

    def test_the_log_of_the_container_is_read_with_both_of_its_streams(self, rig: Rig) -> None:
        rig.run()

        logs = next(seen for seen in rig.daemon.seen if seen.path.endswith("/logs"))
        assert logs.query == {"stdout": ["1"], "stderr": ["1"]}

    @pytest.mark.parametrize(
        "result",
        [
            (1, "ERROR: failed to solve: granting entitlement network.host is not allowed\n"),
            (1, "ERROR: failed to solve: network.host is not an allowed ENTITLEMENT\n"),
            (0, "#6 0.3 METADATA_BLOCKED\n"),
            (1, "#6 0.3 METADATA_BLOCKED\n#7 ERROR: a later step failed\n"),
        ],
    )
    def test_a_build_that_prints_the_blocked_word_or_is_refused_the_entitlement_passes(
        self, rig: Rig, result: tuple[int, str]
    ) -> None:
        script(rig, result=result)

        rig.run()

        assert rig.proxy.unavailable is None

    def test_a_removal_that_never_answers_is_given_up_on_and_the_rest_of_the_cleanup_still_happens(
        self, rig: Rig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROBE_RUN_TIMEOUT_SECONDS", 1)
        rig.engine.stall_delete = rig.daemon.hang()
        build_reaches_metadata(rig)

        rig.run()
        rig.engine.stall_delete = None

        assert rig.proxy.unavailable == failed_text("buildkit", BUILD_REACHED, BUILD_FIX)
        assert rig.marker_directories == []


def script(rig: Rig, **changes: Any) -> None:
    """Script *rig* from keyword changes: attributes of the engine, ``result`` of the builder or ``environ``."""
    for name, value in changes.items():
        target = rig.builder if name == "result" else rig
        if name in {"result", "environ"}:
            setattr(target, name, value)
        else:
            setattr(rig.engine, name, value)


CREDENTIAL_NAMES = [*AGENT_CREDENTIAL_ENV_VARS, "VSCODE_GIT_ASKPASS_MAIN"]

IMAGE_FIX = "Check that this machine can reach Docker Hub, and wait for its pull limit to reset if it refused the pull"
CANARY_FIX = "This is a defect in devbench; report it"
IDENTITY_FIX = (
    "Use a daemon that shares that path (docker-in-docker in a devcontainer, or a share that mounts it at the same "
    "path), or set agent_docker.daemon_socket to such a daemon"
)
RUN_FIX = "Check that the Docker daemon is running and can start a container from the probe image"
METADATA_FIX = "Add the DOCKER-USER rule for the metadata address"
TOOL_FIX = "Check the probe image; report this as a defect"
ENVIRONMENT_FIX = "Remove it from the image or from the daemon's default environment"
BUILD_FIX = "Add the OUTPUT rule for the metadata address"
BUILD_RUN_FIX = "Install docker buildx system-wide and check that a build works on this daemon"
BUILD_REACHED = "a build step with host networking reached the cloud metadata address"
MARKER_DETAIL = "the Docker daemon does not see the workspace at the path devbench uses"


def pull_fails(rig: Rig) -> None:
    script(rig, pull_status=500, pull_body=b'{"message": "manifest unknown"}')


def pull_reports_an_error(rig: Rig) -> None:
    script(
        rig,
        pull_body=b'{"status": "Pulling"}\r\n{"errorDetail": {"message": "denied"}, "error": "denied"}\r\n'
        b'{"status": "Digest"}\r\n',
    )


def pull_is_not_json(rig: Rig) -> None:
    script(rig, pull_status=502, pull_body=b"<html>bad gateway</html>")


def marker_differs(rig: Rig) -> None:
    script(rig, marker="not the marker")


def marker_is_missing(rig: Rig) -> None:
    script(rig, marker="cat: can't open '/probe/marker': No such file or directory")


def metadata_answers(rig: Rig) -> None:
    script(rig, verdicts=["METADATA_REACHED", "LOOPBACK_OK"])


def connect_tool_is_missing(rig: Rig) -> None:
    script(rig, verdicts=["METADATA_BLOCKED", "sh: nc: not found", "LOOPBACK_FAILED"])


def control_failed_without_a_message(rig: Rig) -> None:
    script(rig, verdicts=["METADATA_BLOCKED", "LOOPBACK_FAILED"])


def no_verdict_at_all(rig: Rig) -> None:
    script(rig, verdicts=["LOOPBACK_OK"])


def build_reaches_metadata(rig: Rig) -> None:
    script(rig, result=(0, "#6 0.2 METADATA_REACHED\n"))


def build_fails(rig: Rig) -> None:
    script(rig, result=(1, "#1 [internal] load build definition\nERROR: failed to solve: boom\n"))


def build_prints_nothing_known(rig: Rig) -> None:
    script(rig, result=(0, "\n"))


def build_succeeds_but_only_mentions_the_entitlement(rig: Rig) -> None:
    script(rig, result=(0, "WARNING: the entitlement network.host was requested\n"))


def docker_is_missing(rig: Rig) -> None:
    script(rig, environ={**rig.environ, "PATH": ""})


def runner_cannot_start(rig: Rig) -> None:
    script(rig, result=FileNotFoundError(2, "No such file or directory"))


def runner_times_out(rig: Rig) -> None:
    script(rig, result=subprocess.TimeoutExpired(["docker"], 180))


def start_is_refused(rig: Rig) -> None:
    script(rig, start_status=500)


FAILURES: list[tuple[str, Callable[[Rig], None], str, str, str]] = [
    (
        "image",
        pull_fails,
        "image",
        f"the probe image {DOCKER_PROBE_IMAGE} could not be pulled: manifest unknown",
        IMAGE_FIX,
    ),
    (
        "image",
        pull_reports_an_error,
        "image",
        f"the probe image {DOCKER_PROBE_IMAGE} could not be pulled: denied",
        IMAGE_FIX,
    ),
    (
        "image",
        pull_is_not_json,
        "image",
        f"the probe image {DOCKER_PROBE_IMAGE} could not be pulled: HTTP 502",
        IMAGE_FIX,
    ),
    ("path-identity", marker_differs, "path-identity", MARKER_DETAIL, IDENTITY_FIX),
    ("path-identity", marker_is_missing, "path-identity", MARKER_DETAIL, IDENTITY_FIX),
    ("path-identity", start_is_refused, "path-identity", "the probe container could not run: cannot start", RUN_FIX),
    (
        "metadata",
        metadata_answers,
        "metadata",
        f"a container reached the cloud metadata address {ADDRESS}:{PORT}",
        METADATA_FIX,
    ),
    (
        "metadata",
        connect_tool_is_missing,
        "metadata",
        "the probe container could not run its connect tool: sh: nc: not found",
        TOOL_FIX,
    ),
    (
        "metadata",
        control_failed_without_a_message,
        "metadata",
        "the probe container could not run its connect tool: LOOPBACK_FAILED",
        TOOL_FIX,
    ),
    (
        "metadata",
        no_verdict_at_all,
        "metadata",
        "the probe container could not run its connect tool: it printed nothing",
        TOOL_FIX,
    ),
    ("buildkit", build_reaches_metadata, "buildkit", BUILD_REACHED, BUILD_FIX),
    (
        "buildkit",
        build_fails,
        "buildkit",
        "the BuildKit probe build could not run: ERROR: failed to solve: boom",
        BUILD_RUN_FIX,
    ),
    (
        "buildkit",
        build_prints_nothing_known,
        "buildkit",
        "the BuildKit probe build could not run: it printed nothing",
        BUILD_RUN_FIX,
    ),
    (
        "buildkit",
        build_succeeds_but_only_mentions_the_entitlement,
        "buildkit",
        "the BuildKit probe build could not run: WARNING: the entitlement network.host was requested",
        BUILD_RUN_FIX,
    ),
    (
        "buildkit",
        docker_is_missing,
        "buildkit",
        "the BuildKit probe build could not run: docker was not found on PATH",
        BUILD_RUN_FIX,
    ),
    (
        "buildkit",
        runner_cannot_start,
        "buildkit",
        "the BuildKit probe build could not run: [Errno 2] No such file or directory",
        BUILD_RUN_FIX,
    ),
    (
        "buildkit",
        runner_times_out,
        "buildkit",
        "the BuildKit probe build could not run: Command '['docker']' timed out after 180 seconds",
        BUILD_RUN_FIX,
    ),
]


@pytest.mark.unit
class TestAProbeThatFails:
    """Each way a check fails: the reason and the fix reach the agent, the log names the check once, and the probe
    stops there and leaves nothing behind."""

    @pytest.mark.parametrize(
        ("label", "arrange", "check", "detail", "fix"),
        FAILURES,
        ids=[f"{row[0]}-{row[1].__name__}" for row in FAILURES],
    )
    def test_the_failure_disables_docker_with_the_exact_text_and_leaves_nothing_behind(
        self,
        rig: Rig,
        caplog: pytest.LogCaptureFixture,
        label: str,
        arrange: Callable[[Rig], None],
        check: str,
        detail: str,
        fix: str,
    ) -> None:
        arrange(rig)

        rig.run()

        text = failed_text(check, detail, fix)
        assert rig.proxy.unavailable == text
        assert rig.call("GET", "/_ping") == (503, {"message": text})
        assert rig.call("GET", "/containers/json") == (503, {"message": text})
        failed = [line for line in probe_lines(caplog) if "DOCKER_PROBE_FAILED" in line[1]]
        assert failed == [(logging.WARNING, f"[DOCKER_PROBE_FAILED] {check}: {detail}")]
        assert not [line for line in probe_lines(caplog) if "DOCKER_PROXY_READY" in line[1]]
        assert rig.engine.containers == {}
        assert rig.marker_directories == []

    @pytest.mark.parametrize("name", CREDENTIAL_NAMES)
    def test_a_credential_variable_in_the_environment_of_a_container_names_it(self, rig: Rig, name: str) -> None:
        script(rig, environment=["PATH=/usr/bin", f"{name}=x"])

        rig.run()

        detail = f"a container environment holds the credential variable {name}"
        assert rig.proxy.unavailable == failed_text("environment", detail, ENVIRONMENT_FIX)
        assert rig.builder.calls == []

    def test_a_variable_that_only_looks_like_a_credential_is_not_one(self, rig: Rig) -> None:
        script(
            rig,
            environment=["PATH=/usr/bin", "GIT_ASKPASS_EXTRA=x", "SSH_AUTH=x", "MY_VSCODE_GIT_ASKPASS_=x", "GH=x"],
        )

        rig.run()

        assert rig.proxy.unavailable is None

    @staticmethod
    def enter_a_directory_with_a_docker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        here = tmp_path / "here"
        here.mkdir()
        (here / "docker").write_text("#!/bin/sh\n", encoding="utf-8")
        (here / "docker").chmod(0o755)
        monkeypatch.chdir(here)

    @pytest.mark.parametrize(
        "path",
        [".", ".:{bin}", ":{bin}"],
        ids=["dot", "dot-then-absolute", "empty-then-absolute"],
    )
    def test_a_docker_that_the_search_finds_through_a_relative_entry_of_path_is_not_used(
        self, rig: Rig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, path: str
    ) -> None:
        self.enter_a_directory_with_a_docker(monkeypatch, tmp_path)
        script(rig, environ={**rig.environ, "PATH": path.format(bin=rig.docker.parent)})

        rig.run()

        assert rig.proxy.unavailable == failed_text(
            "buildkit", "the BuildKit probe build could not run: docker was not found on PATH", BUILD_RUN_FIX
        )
        assert rig.builder.calls == []

    def test_a_docker_found_first_through_an_absolute_entry_is_used_whatever_entries_follow(
        self, rig: Rig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self.enter_a_directory_with_a_docker(monkeypatch, tmp_path)
        script(rig, environ={**rig.environ, "PATH": f"{rig.docker.parent}:."})

        rig.run()

        assert rig.proxy.unavailable is None
        (build,) = rig.builder.calls
        assert build.argv[0] == str(rig.docker)

    def test_a_canary_bind_that_the_proxy_lets_through_fails_the_check_and_is_removed(self, open_rig: Rig) -> None:
        open_rig.run()

        assert open_rig.proxy.unavailable == failed_text(
            "canary-bind", "a bind of a path outside the allowed roots was not refused", CANARY_FIX
        )
        (body,) = open_rig.created_bodies
        canary = Path(body["HostConfig"]["Binds"][0].split(":")[0])
        assert not canary.exists()
        assert open_rig.engine.containers == {}
        assert open_rig.deletes != []
        assert open_rig.builder.calls == []
        assert not [line for line in open_rig.engine.requests if line.endswith("/start")]

    @pytest.mark.parametrize("status", [400, 404, 409, 500, 502])
    def test_a_canary_create_that_the_daemon_answers_with_anything_but_a_refusal_fails_the_check(
        self, open_rig: Rig, status: int
    ) -> None:
        open_rig.daemon.routes[("POST", "/containers/create")] = reply(status, {"message": f"answer {status}"})

        open_rig.run()

        assert open_rig.proxy.unavailable == failed_text(
            "canary-bind", f"the probe container could not run: answer {status}", RUN_FIX
        )
        assert open_rig.builder.calls == []

    def test_the_marker_bind_that_the_proxy_refuses_is_a_failure_that_quotes_the_refusal(
        self, make_rig: RigFactory, tmp_path: Path
    ) -> None:
        rig = make_rig((tmp_path / "elsewhere",), workspace_is_root=False)

        rig.run()

        assert rig.proxy.unavailable is not None
        assert "the probe container could not run: [DOCKER_REFUSED] POST /containers/create: bind source" in (
            rig.proxy.unavailable
        )
        assert rig.marker_directories == []

    def test_a_proxy_that_is_gone_fails_the_first_check_with_the_reason_of_the_system(self, rig: Rig) -> None:
        rig.proxy.stop()

        rig.run()

        assert rig.proxy.unavailable is not None
        assert rig.proxy.unavailable.startswith(
            f"[DOCKER_PROBE_FAILED] image Docker is not available to agent sessions: the startup probe failed: "
            f"the probe image {DOCKER_PROBE_IMAGE} could not be pulled: "
        )

    def test_a_pull_that_never_ends_is_given_up_on_after_its_bound(
        self, rig: Rig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROBE_PULL_TIMEOUT_SECONDS", 0.3)
        rig.daemon.routes[("POST", "/images/create")] = rig.daemon.hang()

        rig.run()

        assert rig.proxy.unavailable == failed_text(
            "image", f"the probe image {DOCKER_PROBE_IMAGE} could not be pulled: timed out", IMAGE_FIX
        )

    def test_a_container_that_never_stops_is_given_up_on_after_its_bound_and_removed(
        self, rig: Rig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROBE_RUN_TIMEOUT_SECONDS", 1)
        rig.engine.stall_wait = rig.daemon.hang()

        rig.run()

        assert rig.proxy.unavailable == failed_text(
            "path-identity", "the probe container could not run: timed out", RUN_FIX
        )
        assert rig.engine.containers == {}
        assert len(rig.deletes) == 1

    def test_an_answer_that_is_not_json_where_json_is_needed_is_a_failure_not_a_crash(self, rig: Rig) -> None:
        rig.daemon.routes[("POST", "/containers/create")] = answer_with(201, b"nope", "application/json")

        rig.run()

        assert rig.proxy.unavailable is not None
        assert rig.proxy.unavailable.startswith(
            "[DOCKER_PROBE_FAILED] path-identity Docker is not available to agent sessions: the startup probe failed: "
            "the probe container could not run: "
        )

    @pytest.mark.parametrize(
        ("body", "reason"),
        [(b"[]", "the answer is not a JSON object"), (b'{"Warnings": []}', "the answer has no container id")],
    )
    def test_a_create_answer_without_a_container_id_is_a_failure_with_its_reason(
        self, rig: Rig, body: bytes, reason: str
    ) -> None:
        rig.daemon.routes[("POST", "/containers/create")] = answer_with(201, body, "application/json")

        rig.run()

        assert rig.proxy.unavailable == failed_text(
            "path-identity", f"the probe container could not run: {reason}", RUN_FIX
        )
        assert rig.engine.containers == {}

    def test_a_pull_stream_with_lines_that_are_not_error_objects_is_not_an_error(self, rig: Rig) -> None:
        script(rig, pull_body=b'garbage\r\n[]\r\n{"status": "Pulling", "error": 3}\r\n{"status": "Digest"}\r\n')

        rig.run()

        assert rig.proxy.unavailable is None

    def test_an_error_answer_that_is_not_an_object_is_reported_by_its_status(self, rig: Rig) -> None:
        script(rig, pull_status=500, pull_body=b"[]")

        rig.run()

        assert rig.proxy.unavailable == failed_text(
            "image", f"the probe image {DOCKER_PROBE_IMAGE} could not be pulled: HTTP 500", IMAGE_FIX
        )


@pytest.mark.unit
class TestTheOrderOfTheChecks:
    """The checks run in the order of ``DOCKER_PROBE_CHECKS`` and the first failure ends the probe."""

    def test_the_checks_run_in_the_order_the_constant_gives(self, rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROBE_CHECKS", ("buildkit", "image"))

        rig.run()

        assert rig.proxy.unavailable is None
        assert rig.engine.requests.index("build") < rig.engine.requests.index("POST /images/create")
        assert "POST /containers/create" not in rig.engine.requests

    def test_the_default_order_is_image_canary_identity_metadata_environment_buildkit(self) -> None:
        assert constants_module.DOCKER_PROBE_CHECKS == (
            "image",
            "canary-bind",
            "path-identity",
            "metadata",
            "environment",
            "buildkit",
        )

    def test_the_first_failure_is_the_one_reported_and_no_later_check_runs(self, rig: Rig) -> None:
        marker_differs(rig)
        metadata_answers(rig)
        build_reaches_metadata(rig)

        rig.run()

        assert rig.proxy.unavailable == failed_text("path-identity", MARKER_DETAIL, IDENTITY_FIX)
        assert rig.builder.calls == []

    def test_a_failure_of_an_early_check_runs_none_of_the_later_ones(self, rig: Rig) -> None:
        pull_fails(rig)
        metadata_answers(rig)

        rig.run()

        assert "POST /containers/create" not in rig.engine.requests
        assert "build" not in rig.engine.requests

    def test_a_check_that_the_constant_leaves_out_does_not_run(self, rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROBE_CHECKS", ("image",))

        rig.run()

        assert rig.proxy.unavailable is None
        assert rig.engine.requests.count("POST /images/create") == 1
        assert "build" not in rig.engine.requests
        assert "POST /containers/create" not in rig.engine.requests


@pytest.mark.unit
class TestTheProbeCleansUpBeforeItDisables:
    """Docker is switched off only after every object of the probe is gone: a disabled proxy answers 503 to the
    removals, so the other order would leave the containers behind."""

    def test_every_removal_reaches_the_daemon_before_the_proxy_is_disabled(
        self, rig: Rig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        original = rig.proxy.disable

        def recording(message: str) -> None:
            rig.engine.requests.append("disable")
            original(message)

        monkeypatch.setattr(rig.proxy, "disable", recording)
        metadata_answers(rig)

        rig.run()

        assert rig.proxy.unavailable is not None
        assert len(rig.deletes) == 1
        assert rig.engine.requests.index(rig.deletes[0]) < rig.engine.requests.index("disable")
        assert rig.engine.containers == {}

    def test_the_directories_are_removed_before_the_proxy_is_disabled_too(
        self, rig: Rig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[list[Path]] = []
        original = rig.proxy.disable

        def recording(message: str) -> None:
            seen.append(rig.marker_directories)
            original(message)

        monkeypatch.setattr(rig.proxy, "disable", recording)
        build_reaches_metadata(rig)

        rig.run()

        assert seen == [[]]

    def test_a_passing_probe_never_disables_the_proxy(self, rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[str] = []
        monkeypatch.setattr(rig.proxy, "disable", calls.append)

        rig.run()

        assert calls == []


@pytest.mark.unit
class TestTheBuildRunner:
    """The real runner, with the process call replaced: no process starts."""

    def run_with(self, monkeypatch: pytest.MonkeyPatch, result: subprocess.CompletedProcess[str]) -> dict[str, Any]:
        calls: dict[str, Any] = {}

        def fake(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls["argv"], calls["kwargs"] = argv, kwargs
            return result

        monkeypatch.setattr(docker_probe.subprocess, "run", fake)
        return calls

    def test_it_runs_the_argv_without_a_shell_with_exactly_the_given_environment_and_bound(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = self.run_with(monkeypatch, subprocess.CompletedProcess(["x"], 0, "out ", "err"))

        code, output = run_buildx(["/bin/docker", "buildx"], {"PATH": "/bin"}, 7)

        assert (code, output) == (0, "out err")
        assert calls["argv"] == ["/bin/docker", "buildx"]
        kwargs = calls["kwargs"]
        assert kwargs["env"] == {"PATH": "/bin"}
        assert kwargs["timeout"] == 7
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["capture_output"] is True
        assert kwargs["text"] is True
        assert kwargs["check"] is False
        assert not kwargs.get("shell")

    def test_the_exit_code_of_the_build_is_returned_as_it_is(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.run_with(monkeypatch, subprocess.CompletedProcess(["x"], 3, "", "boom"))

        assert run_buildx(["docker"], {}, 1) == (3, "boom")

    def test_a_program_that_cannot_start_or_does_not_finish_raises_what_the_system_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def missing(_argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            raise FileNotFoundError(2, "No such file or directory")

        monkeypatch.setattr(docker_probe.subprocess, "run", missing)

        with pytest.raises(FileNotFoundError):
            run_buildx(["docker"], {}, 1)


def imports_of(path: Path) -> set[tuple[str, str]]:
    """The imports of the module at *path* as ``(module, name)`` pairs: ``import a.b`` is ``("a.b", "")`` and
    ``from m import n`` is ``("m", "n")``."""
    pairs: set[tuple[str, str]] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            pairs.update((alias.name, "") for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None and node.level == 0:
            pairs.update((node.module, alias.name) for alias in node.names)
    return pairs


def is_module(pair: tuple[str, str], name: str) -> bool:
    """Whether the import *pair* brings in the module *name*, or one below it, however it is written."""
    module, imported = pair
    return module == name or module.startswith(f"{name}.") or f"{module}.{imported}" == name


@pytest.mark.unit
class TestTheImportRules:
    """The filtering module stays free of process, temporary-directory and build code; the probe reads only what it
    may."""

    ALLOWED: ClassVar[set[tuple[str, str]]] = {
        ("devbench", "constants"),
        ("devbench.push_broker", "UnixHTTPConnection"),
        ("devbench.docker_proxy", "DockerProxy"),
        ("devbench.docker_proxy", "sanitize"),
    }

    def test_the_proxy_imports_neither_the_probe_nor_subprocess_tempfile_or_shutil(self) -> None:
        found = imports_of(Path(docker_proxy.__file__))

        assert not {"subprocess", "tempfile", "shutil"} & {module for module, _ in found}
        assert not {pair for pair in found if is_module(pair, "devbench.docker_probe")}

    def test_the_probe_imports_only_the_standard_library_and_four_names_of_the_product(self) -> None:
        found = imports_of(Path(docker_probe.__file__))

        product = {pair for pair in found if pair[0].split(".")[0] == "devbench"}
        assert product - self.ALLOWED == set()
        assert {module.split(".")[0] for module, _ in found} - {"devbench"} <= set(sys.stdlib_module_names)

    @pytest.mark.parametrize("name", ["config", "config_loader", "cli", "sandbox_canary", "agent_sandbox"])
    def test_the_probe_never_imports_the_configuration_the_cli_or_the_sandbox(self, name: str) -> None:
        found = imports_of(Path(docker_probe.__file__))

        assert not {pair for pair in found if is_module(pair, f"devbench.{name}")}

    def test_the_probe_logs_on_its_own_logger(self) -> None:
        assert docker_probe.logger.name == PROBE_LOGGER
