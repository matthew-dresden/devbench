"""Finding the Docker daemon and proving the proxy in front of it before an agent session uses it (spec 2 FR-17).

Detection picks the daemon the proxy forwards to: the configured socket, or else the first default socket of the
platform that answers a bounded ``HEAD /_ping``. The startup probe runs once, after the proxy listens and before the
first agent command. It makes six checks, in the order of ``constants.DOCKER_PROBE_CHECKS``, and the first failure
ends it: the probe image can be pulled, a bind of a path outside the allowed roots is refused, the daemon sees the
workspace at the path devbench uses, no container reaches the cloud metadata address, no container carries a
credential variable and a BuildKit step with host networking cannot reach the metadata address either. Every call goes
through the proxy's own socket, so the proxy's rules are part of what is tested.

When a check fails the probe removes every object it made through the proxy, and only then switches Docker off for
agents with :meth:`devbench.docker_proxy.DockerProxy.disable`: a disabled proxy answers every request, the removals
included, with a 503. The proxy never imports this module; this module imports the proxy, the constants and the
transport of the push broker, and nothing of the configuration, the CLI or the sandbox.
"""

from __future__ import annotations

import contextlib
import http
import http.client
import json
import logging
import re
import secrets
import shutil
import string
import subprocess
import tempfile
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from devbench import constants
from devbench.docker_proxy import DockerProxy, sanitize
from devbench.push_broker import UnixHTTPConnection

logger = logging.getLogger(__name__)

#: Runs ``docker buildx build``: the argument vector, the whole environment of the child and the seconds it may take;
#: returns the exit status and the output. It raises ``OSError`` when the program cannot start and
#: ``subprocess.TimeoutExpired`` when the build does not finish in time.
BuildRunner = Callable[[Sequence[str], Mapping[str, str], float], tuple[int, str]]

_CONFIGURED_SILENT = "the configured socket {path} did not answer"
_NONE_ANSWERED = "no Docker daemon answered on {candidates}"


def socket_candidates(templates: Sequence[str], home: Path, environ: Mapping[str, str]) -> tuple[Path, ...]:
    """Return the sockets *templates* name, in order: ``~/`` stands for *home* and ``$NAME`` for a variable of
    *environ*. A template whose variable is unset, empty or not an absolute path is dropped."""
    found = []
    for template in templates:
        text = string.Template(template)
        values = {name: environ.get(name, "") for name in text.get_identifiers()}
        if all(Path(value).is_absolute() for value in values.values()):
            expanded = text.substitute(values)
            found.append(home / expanded[2:] if expanded.startswith("~/") else Path(expanded))
    return tuple(found)


def ping_daemon(socket_file: Path) -> bool:
    """Whether a daemon answers ``HEAD /_ping`` with 200 on *socket_file* within the ping bound."""
    connection = UnixHTTPConnection(str(socket_file), timeout=constants.DOCKER_PROXY_PING_TIMEOUT_SECONDS)
    try:
        connection.request("HEAD", "/_ping")
        return connection.getresponse().status == http.HTTPStatus.OK
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def resolve_upstream_socket(
    configured: Path | None, candidates: Sequence[Path], ping: Callable[[Path], bool]
) -> tuple[Path | None, str]:
    """Pick the daemon the proxy forwards to.

    The configured socket is the only one asked when there is one: if it does not answer there is no daemon, and no
    default is tried in its place. Without one, the first of *candidates* that answers wins.

    Returns:
        The socket and an empty reason, or ``None`` and the sentence that says why there is no daemon.
    """
    if configured is not None:
        if ping(configured):
            return configured, ""
        return None, _CONFIGURED_SILENT.format(path=sanitize(configured))
    for candidate in candidates:
        if ping(candidate):
            return candidate, ""
    return None, _NONE_ANSWERED.format(candidates=", ".join(sanitize(candidate) for candidate in candidates))


@dataclass(frozen=True)
class _Message:
    """What a failed check says: the detail and the fix, each without its final period."""

    detail: str
    fix: str


_PULL = _Message(
    "the probe image {image} could not be pulled: {reason}",
    "Check that this machine can reach Docker Hub, and wait for its pull limit to reset if it refused the pull",
)
_CANARY = _Message(
    "a bind of a path outside the allowed roots was not refused", "This is a defect in devbench; report it"
)
_IDENTITY = _Message(
    "the Docker daemon does not see the workspace at the path devbench uses",
    "Use a daemon that shares that path (docker-in-docker in a devcontainer, or a share that mounts it at the same "
    "path), or set agent_docker.daemon_socket to such a daemon",
)
_METADATA = _Message(
    "a container reached the cloud metadata address {address}:{port}",
    "Add the DOCKER-USER rule for the metadata address",
)
_NO_TOOL = _Message(
    "the probe container could not run its connect tool: {line}", "Check the probe image; report this as a defect"
)
_CREDENTIAL = _Message(
    "a container environment holds the credential variable {name}",
    "Remove it from the image or from the daemon's default environment",
)
_BUILD_REACHED = _Message(
    "a build step with host networking reached the cloud metadata address",
    "Add the OUTPUT rule for the metadata address",
)
_BUILD_RUN = _Message(
    "the BuildKit probe build could not run: {line}",
    "Install docker buildx system-wide and check that a build works on this daemon",
)
_NOT_RUN = _Message(
    "the probe container could not run: {reason}",
    "Check that the Docker daemon is running and can start a container from the probe image",
)

_NOTHING = "it printed nothing"
_NO_DOCKER = "docker was not found on PATH"
_REACHED = "METADATA_REACHED"
_BLOCKED = "METADATA_BLOCKED"
_LOOPBACK_OK = "LOOPBACK_OK"
_ENTITLEMENT = re.compile(r"entitlement.*network\.host|network\.host.*entitlement", re.IGNORECASE)

# The words of the scripts are built at run time (`METADATA_$r`), so that a log that echoes the command never holds
# a word that only the output may hold.
_CONNECT = (
    "if nc -w {timeout} {address} {port} </dev/null >/dev/null 2>&1; then r=REACHED; else r=BLOCKED; fi; "
    "echo METADATA_$r"
)
_CONTAINER_SCRIPT = (
    "cat {mount}/{marker}; " + _CONNECT + "; nc -l -p {loopback} </dev/null >/dev/null 2>&1 & "
    "c=FAILED; for i in 1 2 3 4 5 6 7 8 9 10; do "
    "if e=$(nc -w 1 127.0.0.1 {loopback} </dev/null 2>&1); then c=OK; break; fi; sleep 0.2; done; "
    '[ "$c" = OK ] || echo "$e"; echo LOOPBACK_$c'
)
_DOCKERFILE = "FROM {image}\nRUN --network=host " + _CONNECT + "\n"
_DOCKER = "docker"
_PATH_VARIABLE = "PATH"
_INHERITED_VARIABLES = (_PATH_VARIABLE, "HOME")
_BUILDX_ARGS = (
    "buildx",
    "build",
    "--allow",
    "network.host",
    "--progress",
    "plain",
    "--no-cache",
    "--output",
    "type=cacheonly",
)
_MOUNT_POINT = "/probe"
_LOOPBACK_PORT = 18080
_MARKER_PREFIX = "devbench-probe-marker-"
_CANARY_PREFIX = "devbench-probe-canary-"
_CONTEXT_PREFIX = "devbench-probe-build-"
_DIRECTORY_MODE = 0o755
_FILE_MODE = 0o644
_TOKEN_BYTES = 16


class _CheckFailedError(Exception):
    """A check of the probe failed: its name, what happened and what to do about it, all clean of control characters."""

    def __init__(self, check: str, message: _Message, **values: object) -> None:
        super().__init__(check)
        self.check = check
        self.detail = message.detail.format(**{name: sanitize(value) for name, value in values.items()})
        self.fix = message.fix


def run_buildx(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> tuple[int, str]:
    """Run *argv* with exactly *env* as its environment and no input; return its exit status and its output.

    Raises:
        OSError: The program cannot start.
        subprocess.TimeoutExpired: It did not finish within *timeout* seconds.
    """
    done = subprocess.run(
        list(argv),
        env=dict(env),
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    return done.returncode, done.stdout + done.stderr


def _object(data: bytes) -> dict[str, Any]:
    document = json.loads(data)
    if not isinstance(document, dict):
        raise ValueError("the answer is not a JSON object")
    return document


def _reason(status: int, data: bytes) -> str:
    """The message of a daemon or proxy error answer, or its status when it has none."""
    try:
        message = _object(data).get("message")
    except ValueError:
        message = None
    return message if isinstance(message, str) and message else f"HTTP {status}"


def _pull_error(data: bytes) -> str | None:
    """The first error a pull's stream of JSON lines reports; the daemon answers 200 and says so in the stream."""
    for line in data.decode("utf-8", errors="replace").splitlines():
        with contextlib.suppress(ValueError):
            error = _object(line.encode("utf-8")).get("error")
            if isinstance(error, str):
                return error
    return None


def _first_error(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return next((line for line in lines if "error" in line.lower()), lines[0] if lines else _NOTHING)


@dataclass(frozen=True)
class _Run:
    """The probe container after it ran: the marker it should have printed, its log and its environment."""

    token: str
    lines: list[str]
    environment: list[str]


class _Probe:
    """One run of the six checks, and what it made on the way (containers, directories), so that it can remove them."""

    def __init__(
        self,
        proxy: DockerProxy,
        workspace_root: Path,
        docker_config: Path,
        environ: Mapping[str, str],
        build: BuildRunner,
    ) -> None:
        self._proxy = proxy
        self._workspace = workspace_root
        self._docker_config = docker_config
        self._environ = environ
        self._build = build
        self._containers: list[str] = []
        self._directories: list[Path] = []
        self._run: _Run | None = None

    def execute(self) -> None:
        """Run the checks in order; the first failure raises."""
        checks = {
            "image": self._image,
            "canary-bind": self._canary_bind,
            "path-identity": self._path_identity,
            "metadata": self._metadata,
            "environment": self._environment,
            "buildkit": self._buildkit,
        }
        for name in constants.DOCKER_PROBE_CHECKS:
            try:
                checks[name]()
            except (OSError, http.client.HTTPException, ValueError) as error:
                message = _PULL if name == "image" else _NOT_RUN
                raise _CheckFailedError(name, message, image=constants.DOCKER_PROBE_IMAGE, reason=error) from error

    def cleanup(self) -> None:
        """Remove every container the probe made, through the proxy, and every directory it planted."""
        for identifier in self._containers:
            with contextlib.suppress(OSError, http.client.HTTPException):
                self._request(
                    "DELETE",
                    f"/containers/{identifier}?force=1&v=1",
                    timeout=constants.DOCKER_PROBE_RUN_TIMEOUT_SECONDS,
                )
        for directory in self._directories:
            shutil.rmtree(directory, ignore_errors=True)

    def _request(self, method: str, path: str, body: object = None, *, timeout: float) -> tuple[int, bytes]:
        connection = UnixHTTPConnection(str(self._proxy.socket), timeout=timeout)
        try:
            payload = None if body is None else json.dumps(body)
            connection.request(
                method, path, body=payload, headers={} if body is None else {"Content-Type": "application/json"}
            )
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def _expect(self, check: str, method: str, path: str, wanted: int, body: object = None) -> bytes:
        status, data = self._request(method, path, body, timeout=constants.DOCKER_PROBE_RUN_TIMEOUT_SECONDS)
        if status != wanted:
            raise _CheckFailedError(check, _NOT_RUN, reason=_reason(status, data))
        return data

    def _plant(self, parent: Path | None, prefix: str, name: str) -> tuple[Path, str]:
        """Make a directory with a file *name* that holds a random text; return the directory and the text."""
        directory = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
        self._directories.append(directory)
        directory.chmod(_DIRECTORY_MODE)
        text = secrets.token_hex(_TOKEN_BYTES)
        (directory / name).write_text(text + "\n", encoding="utf-8")
        (directory / name).chmod(_FILE_MODE)
        return directory, text

    @staticmethod
    def _container_body(directory: Path, command: Sequence[str]) -> dict[str, Any]:
        return {
            "Image": constants.DOCKER_PROBE_IMAGE,
            "Cmd": list(command),
            "Tty": True,
            "HostConfig": {
                "Binds": [f"{directory}:{_MOUNT_POINT}:ro"],
                "Memory": constants.DOCKER_PROBE_MEMORY_BYTES,
            },
        }

    def _created(self, data: bytes) -> str:
        identifier = _object(data).get("Id")
        if not isinstance(identifier, str) or not identifier:
            raise ValueError("the answer has no container id")
        self._containers.append(identifier)
        return identifier

    def _image(self) -> None:
        name, _, digest = constants.DOCKER_PROBE_IMAGE.partition("@")
        path = f"/images/create?{urllib.parse.urlencode({'fromImage': name, 'tag': digest})}"
        status, data = self._request("POST", path, timeout=constants.DOCKER_PROBE_PULL_TIMEOUT_SECONDS)
        reason = _pull_error(data) if status == http.HTTPStatus.OK else _reason(status, data)
        if reason is not None:
            raise _CheckFailedError("image", _PULL, image=constants.DOCKER_PROBE_IMAGE, reason=reason)

    def _canary_bind(self) -> None:
        directory, _ = self._plant(None, _CANARY_PREFIX, constants.DOCKER_PROBE_CANARY_FILE_NAME)
        body = self._container_body(directory, ["true"])
        status, data = self._request(
            "POST", "/containers/create", body, timeout=constants.DOCKER_PROBE_RUN_TIMEOUT_SECONDS
        )
        if status == http.HTTPStatus.FORBIDDEN:
            return
        if status == http.HTTPStatus.CREATED:
            self._created(data)
            raise _CheckFailedError("canary-bind", _CANARY)
        raise _CheckFailedError("canary-bind", _NOT_RUN, reason=_reason(status, data))

    def _container(self, check: str) -> _Run:
        """Run the probe container once and keep what it printed: the first check to need it runs it."""
        if self._run is None:
            state = self._workspace / constants.WORKSPACE_STATE_DIR_NAME
            state.mkdir(exist_ok=True)
            directory, token = self._plant(state, _MARKER_PREFIX, constants.DOCKER_PROBE_MARKER_FILE_NAME)
            script = _CONTAINER_SCRIPT.format(
                mount=_MOUNT_POINT,
                marker=constants.DOCKER_PROBE_MARKER_FILE_NAME,
                timeout=constants.DOCKER_PROBE_METADATA_TIMEOUT_SECONDS,
                address=constants.DOCKER_PROBE_METADATA_ADDRESS,
                port=constants.DOCKER_PROBE_METADATA_PORT,
                loopback=_LOOPBACK_PORT,
            )
            body = self._container_body(directory, ["sh", "-c", script])
            created = self._expect(check, "POST", "/containers/create", http.HTTPStatus.CREATED, body)
            identifier = self._created(created)
            self._expect(check, "POST", f"/containers/{identifier}/start", http.HTTPStatus.NO_CONTENT)
            self._expect(check, "POST", f"/containers/{identifier}/wait", http.HTTPStatus.OK)
            log = self._expect(check, "GET", f"/containers/{identifier}/logs?stdout=1&stderr=1", http.HTTPStatus.OK)
            inspected = self._expect(check, "GET", f"/containers/{identifier}/json", http.HTTPStatus.OK)
            environment = (_object(inspected).get("Config") or {}).get("Env") or []
            lines = [line.strip() for line in log.decode("utf-8", errors="replace").splitlines()]
            self._run = _Run(token, lines, [str(entry) for entry in environment])
        return self._run

    def _path_identity(self) -> None:
        run = self._container("path-identity")
        if run.lines[:1] != [run.token]:
            raise _CheckFailedError("path-identity", _IDENTITY)

    def _metadata(self) -> None:
        lines = self._container("metadata").lines
        if _REACHED in lines:
            raise _CheckFailedError(
                "metadata",
                _METADATA,
                address=constants.DOCKER_PROBE_METADATA_ADDRESS,
                port=constants.DOCKER_PROBE_METADATA_PORT,
            )
        if _BLOCKED not in lines or _LOOPBACK_OK not in lines:
            line = next((line for line in lines[1:] if line not in (_BLOCKED, _LOOPBACK_OK)), _NOTHING)
            raise _CheckFailedError("metadata", _NO_TOOL, line=line)

    def _environment(self) -> None:
        for entry in self._container("environment").environment:
            name = entry.partition("=")[0]
            if name in constants.AGENT_CREDENTIAL_ENV_VARS or name.startswith(constants.AGENT_CREDENTIAL_ENV_PREFIXES):
                raise _CheckFailedError("environment", _CREDENTIAL, name=name)

    def _buildkit(self) -> None:
        docker = shutil.which(_DOCKER, path=self._environ.get(_PATH_VARIABLE, ""))
        if docker is None or not Path(docker).is_absolute():
            raise _CheckFailedError("buildkit", _BUILD_RUN, line=_NO_DOCKER)
        context = Path(tempfile.mkdtemp(prefix=_CONTEXT_PREFIX))
        self._directories.append(context)
        script = {
            "image": constants.DOCKER_PROBE_IMAGE,
            "timeout": constants.DOCKER_PROBE_METADATA_TIMEOUT_SECONDS,
            "address": constants.DOCKER_PROBE_METADATA_ADDRESS,
            "port": constants.DOCKER_PROBE_METADATA_PORT,
        }
        (context / "Dockerfile").write_text(_DOCKERFILE.format(**script), encoding="utf-8")
        env = {
            **{name: self._environ.get(name, "") for name in _INHERITED_VARIABLES},
            constants.DOCKER_HOST_ENV_VAR: constants.DOCKER_HOST_URL_TEMPLATE.format(socket=self._proxy.socket),
            constants.DOCKER_CONFIG_ENV_VAR: str(self._docker_config),
            **dict.fromkeys(constants.AGENT_DOCKER_ENV_CLEARED, ""),
        }
        argv = [docker, *_BUILDX_ARGS, str(context)]
        try:
            code, output = self._build(argv, env, constants.DOCKER_PROBE_BUILD_TIMEOUT_SECONDS)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise _CheckFailedError("buildkit", _BUILD_RUN, line=error) from error
        if _REACHED in output:
            raise _CheckFailedError("buildkit", _BUILD_REACHED)
        if _BLOCKED in output or (code != 0 and _ENTITLEMENT.search(output)):
            return
        raise _CheckFailedError("buildkit", _BUILD_RUN, line=_first_error(output))


def run_startup_probe(
    proxy: DockerProxy,
    *,
    workspace_root: Path,
    docker_config: Path,
    environ: Mapping[str, str],
    build: BuildRunner = run_buildx,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Prove the daemon behind the started *proxy* and switch Docker off for agents if it fails a check.

    Call it only while ``proxy.unavailable`` is ``None``. On a failure the probe removes what it made, then calls
    :meth:`DockerProxy.disable` with the 503 text (the check, what happened and the fix) and logs the failed check;
    on success it logs the daemon it passed on. It never raises for a failed check.

    Args:
        proxy: The started proxy; its socket is where every call goes.
        workspace_root: The workspace; the marker directory is made inside its ``.devbench`` directory.
        docker_config: The empty ``DOCKER_CONFIG`` directory of the run, for the build.
        environ: The environment ``PATH`` and ``HOME`` of the build are read from; nothing else of it reaches the build.
        build: Runs ``docker buildx build``; tests give a fake.
        clock: Seconds, for the duration the probe logs.
    """
    started = clock()
    probe = _Probe(proxy, workspace_root, docker_config, environ, build)
    failure: _CheckFailedError | None = None
    try:
        probe.execute()
    except _CheckFailedError as error:
        failure = error
    finally:
        probe.cleanup()
    if failure is None:
        logger.info(constants.DOCKER_PROXY_READY_LOG_FORMAT, sanitize(proxy.upstream))
    else:
        reason = f"the startup probe failed: {failure.detail}. {failure.fix}"
        tag = f"{constants.DOCKER_PROBE_FAILED_TAG} {failure.check}"
        proxy.disable(constants.DOCKER_UNAVAILABLE_TEMPLATE.format(tag=tag, reason=reason))
        logger.warning(constants.DOCKER_PROBE_FAILED_LOG_FORMAT, failure.check, failure.detail)
    logger.info(constants.DOCKER_PROBE_TOOK_LOG_FORMAT, clock() - started)
