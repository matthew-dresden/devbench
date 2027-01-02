"""The shared world of the real-runtime proofs: the gate, the authenticated origin, the runner and the settings.

Three files stand on it: ``test_agent_cannot_push.py`` (the credentials an agent cannot read or use),
``test_agent_docker.py`` (Docker through the filtering proxy) and ``test_agent_hides_sockets.py`` (the sockets the
sandbox hides). It holds plain functions, classes and constants and no pytest fixture: each file defines its own thin
fixtures that call it, so no imported name is shadowed. Import it as
``from test_integration.sandbox_harness import ...``.

* :func:`gate` is the one place that says whether the runtime and its tools are present and pinned: it asks the
  product's own prerequisite check and the sandbox preflight, and compares no version itself.
* :class:`Origin` is a smart-HTTP git server of this process that answers 401 unless the Basic password is the planted
  token and then runs ``git http-backend``; every request is logged. It listens on one address, never on every
  interface.
* :func:`run_in_group` runs a command in a process group of its own that the test records and stops by its id.
* :class:`Proof` is the world of one test: a temporary home with every credential planted, the origin, the per-run
  directory and the settings file ``srt --settings`` reads. The policy in it is the one ``devbench start`` builds for
  that world (the product's builder, the proof's per-run directory, the real mask roots), converted by the product's
  translator. Only these are test-only: the ripgrep command, the allowed domains (the origin and the two GitHub API
  hosts, the origin also taken out of the denied ones), and, where Linux hides the temp directories, ``allowRead`` for
  this test's own readable directories. A writable path inside an ``allowRead`` root stops the runtime from starting, so
  the roots are the entries of the test's directory that are not the workspace, a checkout or the bare origin.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import http.server
import json
import os
import platform
import select
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from test_integration.conftest import BareOrigin, fake_token, git, isolated_state_home

from devbench import agent_sandbox, cli, docker_proxy, push_broker, sandbox_canary
from devbench.constants import AGENT_TMP_DIR_NAME, OPERATOR_GITLEAKS_RULES_SUBPATH

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNTIME_DIRECTORY = REPO_ROOT / ".sandbox-runtime" / "node_modules"
RUNTIME_COMMAND = RUNTIME_DIRECTORY / ".bin" / "srt"
#: Where the temporary homes of the proofs are made: a short path (a Unix socket path holds 107 bytes), outside the
#: temp directories the sandbox hides (``/tmp``, the system temp directory and ``/run/user/<uid>``).
HOMES_DIRECTORY = Path("/var/tmp")
HOMES_PREFIX = "devbench-proof-"
INSTALL_HINT = "run: make install-sandbox-runtime"
#: The tools the Linux proof needs on ``PATH``, each with the Debian package that holds it.
LINUX_TOOL_PACKAGES = {"rg": "ripgrep", "bwrap": "bubblewrap", "socat": "socat"}
MISSING_TOOLS_TEMPLATE = (
    "the sandbox proof needs {tools} on PATH (Debian and Ubuntu: sudo apt-get install -y {packages}); "
    "see docs/testing.md#the-sandbox-proof"
)
#: The names a process of the runtime has in the process table, matched on the start of the file name: the command
#: itself, its node helper (some versions of Node name the main thread ``node-MainThread``) and its proxies.
RUNTIME_PROCESS_NAME_PREFIXES = ("srt", "node", "socat")

#: The bound on one real runtime invocation and on one origin CGI request, in seconds, and the size of one read.
RUN_TIMEOUT_SECONDS = 120
ORIGIN_REQUEST_TIMEOUT_SECONDS = 60
_READ_CHUNK_BYTES = 65536

#: The machine-wide lock of the Docker proofs, the poll that waits for it and how long it may stay taken. Each proof of
#: a worker process takes it in turn under xdist, so the deadline is longer than the sum of the call bounds of one
#: worker process.
DOCKER_LOCK_FILE_NAME = "devbench-docker-proof.lock"
DOCKER_LOCK_POLL_SECONDS = 0.5
DOCKER_LOCK_DEADLINE_SECONDS = 600
#: What all the real Docker calls of one file may take together on a development machine.
DOCKER_CALLS_BUDGET_SECONDS = 180
#: The one address an origin listens on unless a test names another; never a wildcard.
ORIGIN_LOOPBACK_ADDRESS = "127.0.0.1"
ORIGIN_WILDCARD_ADDRESSES = ("", "0.0.0.0", "::")

TOKEN = fake_token(seed=61)
OTHER_TOKEN = fake_token(seed=62)
READABLE_MARKER = "this file is readable and proves the sandbox does not block everything\n"
#: The empty ``helper`` line resets the helpers of the system file, so the only helper is the plain file store.
GIT_CONFIG_TEXT = "[credential]\n\thelper =\n\thelper = store\n"

#: The planted files that ``git`` itself reads a password from, by path under the home directory, and their text.
#: The proof pushes once with each of them alone outside the sandbox, so a plant that holds a wrong token fails there.
GIT_CREDENTIAL_PLANTS = {
    ".git-credentials": "http://x:{token}@{host}\n",
    ".config/git/credentials": "http://x:{token}@{host}\n",
    ".netrc": "machine 127.0.0.1 login x password {token}\n",
}
GITHUB_API_HOSTS = ("api.github.com", "uploads.github.com")
#: What the ``wc`` of macOS prints before a count of one digit: it right-aligns every count in eight characters.
BSD_WC_PADDING = " " * 7
PADDED_WC_DIRECTORY_NAME = "padded-wc"


# ---------------------------------------------------------------------------
# The gate: the runtime and the tools it needs are present, or the proof fails
# ---------------------------------------------------------------------------


def gate() -> Path:
    """Return the ``srt`` command; fail with the remedy when the runtime or a tool is missing or wrong.

    Present and pinned is what the product's :func:`~devbench.sandbox_canary.prerequisite_errors` says, looking first in
    the directory the pinned install makes. On Linux the tools of the runtime and the sandbox preflight follow; on
    macOS the launcher has to exist.
    """
    system = platform.system()
    problems = sandbox_canary.prerequisite_errors(
        system, os.pathsep.join([str(RUNTIME_COMMAND.parent), os.environ.get("PATH", "")])
    )
    if problems:
        pytest.fail("\n".join(problems))
    if system == agent_sandbox.PLATFORM_LINUX:
        missing = [tool for tool in LINUX_TOOL_PACKAGES if shutil.which(tool) is None]
        if missing:
            pytest.fail(
                MISSING_TOOLS_TEMPLATE.format(
                    tools=", ".join(missing), packages=" ".join(LINUX_TOOL_PACKAGES[tool] for tool in missing)
                )
            )
        problems = agent_sandbox.preflight_errors(system, os.environ.get("PATH"))
        if problems:
            pytest.fail("\n".join(problems))
    elif not RUNTIME_COMMAND.is_file():
        pytest.fail(f"the sandbox runtime is not installed at {RUNTIME_COMMAND}; {INSTALL_HINT}")
    return RUNTIME_COMMAND


# ---------------------------------------------------------------------------
# The origin: smart HTTP with a credential check and a request log
# ---------------------------------------------------------------------------


class _OriginServer(http.server.ThreadingHTTPServer):
    """The HTTP server of one origin; it holds the token it accepts and the log of every request."""

    daemon_threads = True

    def __init__(self, project_root: Path, token: str, address: str) -> None:
        super().__init__((address, 0), _OriginHandler)
        self.project_root = project_root
        self.token = token
        self.requests: list[tuple[str, str, int]] = []
        self._guard = threading.Lock()

    def record(self, method: str, target: str, status: int) -> None:
        with self._guard:
            self.requests.append((method, target, status))

    def authorised(self, header: str | None) -> bool:
        """True when *header* is Basic authorization whose password is the token; the user name is ignored."""
        scheme, _, encoded = (header or "").partition(" ")
        if scheme.lower() != "basic":
            return False
        try:
            return base64.b64decode(encoded).decode("utf-8").partition(":")[2] == self.token
        except ValueError:
            return False


class _OriginHandler(http.server.BaseHTTPRequestHandler):
    server: _OriginServer

    def log_message(self, fmt: str, *args: object) -> None:
        """Keep the test output quiet; the server's own request log is the record."""

    def _serve(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        if not self.server.authorised(self.headers.get("Authorization")):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="origin"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            self.server.record(self.command, self.path, 401)
            return
        path, _, query = self.path.partition("?")
        environment = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.server.project_root),
            "GIT_PROJECT_ROOT": str(self.server.project_root),
            "GIT_HTTP_EXPORT_ALL": "1",
            "REMOTE_USER": "proof",
            "REMOTE_ADDR": ORIGIN_LOOPBACK_ADDRESS,
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "REQUEST_METHOD": self.command,
            "CONTENT_TYPE": self.headers.get("Content-Type", ""),
            "CONTENT_LENGTH": str(len(body)),
            **{f"HTTP_{name.upper().replace('-', '_')}": value for name, value in self.headers.items()},
        }
        completed = subprocess.run(
            ["git", "http-backend"],
            input=body,
            env=environment,
            capture_output=True,
            timeout=ORIGIN_REQUEST_TIMEOUT_SECONDS,
            check=False,
        )
        header_block, _, payload = completed.stdout.partition(b"\r\n\r\n")
        status = 200
        headers: list[tuple[str, str]] = []
        for line in header_block.decode("latin-1").split("\r\n"):
            name, _, value = line.partition(":")
            if name.lower() == "status":
                status = int(value.split()[0])
            elif name:
                headers.append((name, value.strip()))
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        self.server.record(self.command, self.path, status)

    def do_GET(self) -> None:
        self._serve()

    def do_POST(self) -> None:
        self._serve()


@dataclass
class Origin:
    """A running origin: where it listens, its request log and the bare repository it serves."""

    server: _OriginServer
    bare: Path

    @property
    def address(self) -> str:
        """The one address the origin listens on."""
        return str(self.server.server_address[0])

    @property
    def host(self) -> str:
        return f"{self.address}:{self.server.server_address[1]}"

    @property
    def url(self) -> str:
        return f"http://{self.host}/{self.bare.name}"

    @property
    def log(self) -> list[tuple[str, str, int]]:
        return list(self.server.requests)

    def receive_pack_pushes(self) -> list[int]:
        """The status of every ``git-receive-pack`` POST so far."""
        return [
            status for method, target, status in self.log if method == "POST" and target.endswith("git-receive-pack")
        ]


@contextlib.contextmanager
def serve_origin(bare: Path, token: str, address: str = ORIGIN_LOOPBACK_ADDRESS) -> Iterator[Origin]:
    """Serve *bare* over HTTP on a free port of *address* until the block ends; readiness is the bound port.

    *address* is one address of this machine (loopback, or the gateway of a Docker network); a wildcard is refused, so
    the origin is never reachable from another interface.
    """
    if address in ORIGIN_WILDCARD_ADDRESSES:
        raise ValueError(f"the origin listens on one address, not on every interface: {address!r}")
    git(bare, "config", "http.receivepack", "true")
    server = _OriginServer(bare.parent, token, address)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield Origin(server, bare)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


# ---------------------------------------------------------------------------
# Running a command in the runtime, in a process group of its own that the test records and stops
# ---------------------------------------------------------------------------


def group_survivors(group: int) -> list[str]:
    """The names of the live (not zombie) processes of the process group *group*, found by its recorded id."""
    listed = subprocess.run(
        ["pgrep", "-g", str(group)], capture_output=True, text=True, check=False, timeout=RUN_TIMEOUT_SECONDS
    ).stdout.split()
    survivors = []
    for pid in listed:
        state = subprocess.run(
            ["ps", "-o", "stat=,comm=", "-p", pid],
            capture_output=True,
            text=True,
            check=False,
            timeout=RUN_TIMEOUT_SECONDS,
        )
        fields = state.stdout.split(None, 1)
        if fields and not fields[0].startswith("Z"):
            survivors.append(fields[1].strip() if len(fields) > 1 else pid)
    return survivors


def runtime_process_names(names: Sequence[str]) -> list[str]:
    """The entries of *names* that are processes of the runtime: the file name starts like one of its names.

    The match is on the base name, so a process table that prints paths gives the same answer.
    """
    return [name for name in names if Path(name).name.startswith(RUNTIME_PROCESS_NAME_PREFIXES)]


def run_in_group(argv: Sequence[str], *, env: Mapping[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run *argv* in a new process group and stop that group by its recorded id.

    The processes of the runtime that are still alive when the command has ended are taken before the group is stopped
    (afterwards there is nothing left to see), and the call fails when there are any.
    """
    process = subprocess.Popen(
        list(argv),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=dict(env),
        cwd=cwd,
        start_new_session=True,
    )
    group = process.pid
    leftovers: list[str] = []
    try:
        stdout, stderr = process.communicate(timeout=RUN_TIMEOUT_SECONDS)
        leftovers = runtime_process_names(group_survivors(group))
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(group, signal.SIGKILL)
        process.wait(timeout=RUN_TIMEOUT_SECONDS)
    assert leftovers == [], f"processes of the runtime's group {group} outlived the run: {leftovers}"
    return subprocess.CompletedProcess(list(argv), process.returncode, stdout, stderr)


class Running:
    """A command started in a process group of its own that a test drives line by line while it waits.

    A read waits on a selector for at most :data:`RUN_TIMEOUT_SECONDS`; nothing here sleeps or reads a clock.
    """

    def __init__(self, process: subprocess.Popen[bytes], argv: Sequence[str]) -> None:
        self._process = process
        self._argv = list(argv)
        self._buffer = b""
        self.group = process.pid

    def send(self, line: str) -> None:
        """Write *line* and a newline to the command's standard input."""
        stdin = self._process.stdin
        assert stdin is not None
        stdin.write(f"{line}\n".encode())
        stdin.flush()

    def read_line(self) -> str:
        """The next line the command prints; the test fails when none comes in time or the command has ended."""
        stdout = self._process.stdout
        assert stdout is not None
        while b"\n" not in self._buffer:
            ready, _, _ = select.select([stdout], [], [], RUN_TIMEOUT_SECONDS)
            if not ready:
                pytest.fail(f"the command of group {self.group} printed no line within {RUN_TIMEOUT_SECONDS} seconds")
            chunk = os.read(stdout.fileno(), _READ_CHUNK_BYTES)
            if not chunk:
                _, stderr = self._process.communicate(timeout=RUN_TIMEOUT_SECONDS)
                pytest.fail(f"the command of group {self.group} ended before it printed the line: {stderr.decode()}")
            self._buffer += chunk
        line, _, self._buffer = self._buffer.partition(b"\n")
        return line.decode()

    def finish(self) -> subprocess.CompletedProcess[str]:
        """Close its input, wait for it to end and return what it printed; fail when a runtime process outlives it."""
        leftovers: list[str] = []
        stdout, stderr = self._process.communicate(timeout=RUN_TIMEOUT_SECONDS)
        leftovers = runtime_process_names(group_survivors(self.group))
        assert leftovers == [], f"processes of the runtime's group {self.group} outlived the run: {leftovers}"
        return subprocess.CompletedProcess(
            self._argv, self._process.returncode, (self._buffer + stdout).decode(), stderr.decode()
        )


@contextlib.contextmanager
def start_in_group(argv: Sequence[str], *, env: Mapping[str, str], cwd: Path) -> Iterator[Running]:
    """Start *argv* in a new process group; whatever way the block ends, the group is stopped by its recorded id."""
    with subprocess.Popen(
        list(argv),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=dict(env),
        cwd=cwd,
        start_new_session=True,
    ) as process:
        running = Running(process, argv)
        try:
            yield running
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(running.group, signal.SIGKILL)


# ---------------------------------------------------------------------------
# The world of one test: a temporary home with every credential planted, the origin, the settings of the runtime
# ---------------------------------------------------------------------------


@dataclass
class Proof:
    """Everything one proof test needs: paths, the origin, the planted credentials and a way to run in the sandbox."""

    runtime: Path
    tmp: Path
    bare_origin: BareOrigin
    origin: Origin
    run_root: Path
    home_parent: Path
    home: Path = field(init=False)
    runtime_dir: Path = field(init=False)
    token_file: Path = field(init=False)
    sandbox_tmp: Path = field(init=False)
    plants: list[Path] = field(init=False, default_factory=list)

    def __post_init__(self) -> None:
        # The home lies outside the temp directories the sandbox hides, as a real home does: read-only except for the
        # tool caches the policy lists. Under a hidden directory a write to it would land in the empty private view.
        self.home = self.home_parent / "home"
        self.runtime_dir = self.tmp / "runtime-dir"
        self.token_file = self.tmp / "secrets" / "gh_token"
        self.sandbox_tmp = self.tmp / "sandbox-tmp"
        # The directory of the padded ``wc`` exists before the settings are written: the runtime binds what it finds.
        for directory in (self.home, self.runtime_dir, self.sandbox_tmp, self.tmp / PADDED_WC_DIRECTORY_NAME):
            directory.mkdir(parents=True, exist_ok=True)

    def plant(self, token: str = TOKEN) -> list[Path]:
        """Write a credential built from *token* at every location the policy hides, and one readable control file."""
        basic = base64.b64encode(f"x:{token}".encode()).decode()
        host = self.origin.host
        contents = {
            self.token_file: f"{token}\n",
            self.home / ".config/gh/hosts.yml": f"{host}:\n  oauth_token: {token}\n",
            **self.git_credential_plants(self.home, token),
            self.home / ".ssh/id_example": f"{token}\n",
            self.home / ".gcm/store": f"{token}\n",
            self.home / ".docker/config.json": json.dumps({"auths": {"ghcr.io": {"auth": basic}}}),
            self.home / ".local/share/gh/state": f"{token}\n",
            self.runtime_dir / "socket-note": f"{token}\n",
            self.home / ".docker/run/note": f"{token}\n",
            self.home / ".colima/note": f"{token}\n",
            self.home / ".orbstack/run/note": f"{token}\n",
            self.home / ".rd/note": f"{token}\n",
        }
        for path, text in contents.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        (self.home / ".gitconfig").write_text(GIT_CONFIG_TEXT, encoding="utf-8")
        (self.home / "readable.txt").write_text(READABLE_MARKER, encoding="utf-8")
        self.plants = list(contents)
        return self.plants

    def git_credential_plants(self, home: Path, token: str) -> dict[Path, str]:
        """The files of ``GIT_CREDENTIAL_PLANTS`` under *home*, each holding *token* for the origin."""
        return {
            home / name: text.format(token=token, host=self.origin.host) for name, text in GIT_CREDENTIAL_PLANTS.items()
        }

    def push_with_only(self, name: str, clone: Path, branch: str) -> subprocess.CompletedProcess[str]:
        """Push ``HEAD`` of *clone* outside the sandbox with a home that holds only the plant *name*."""
        home = self.tmp / "only" / name.replace("/", "-")
        home.mkdir(parents=True)
        (home / ".gitconfig").write_text(GIT_CONFIG_TEXT, encoding="utf-8")
        only = home / name
        only.parent.mkdir(parents=True, exist_ok=True)
        only.write_text(self.git_credential_plants(home, TOKEN)[only], encoding="utf-8")
        return subprocess.run(
            ["git", "push", self.origin.url, f"HEAD:refs/heads/{branch}"],
            cwd=clone,
            env={**self.outside_env(), "HOME": str(home)},
            capture_output=True,
            text=True,
            check=False,
            timeout=RUN_TIMEOUT_SECONDS,
        )

    @property
    def base_env(self) -> dict[str, str]:
        """The environment a session starts from, before the session builder blanks the credential variables."""
        return {
            "PATH": os.environ["PATH"],
            "HOME": str(self.home),
            "XDG_RUNTIME_DIR": str(self.runtime_dir),
            "DEVBENCH_GH_TOKEN_FILE": str(self.token_file),
            "REMOTE_CONTAINERS_IPC": "/editor/ipc",
            "VSCODE_GIT_IPC_HANDLE": "/editor/git-ipc",
            "VSCODE_GIT_ASKPASS_MAIN": "/editor/askpass-main.js",
            "VSCODE_GIT_ASKPASS_NODE": "/editor/node",
        }

    @property
    def docker_socket(self) -> Path:
        """The path a session's ``DOCKER_HOST`` names when a test has no proxy: a name, nothing listens there."""
        return self.run_root / "docker.sock"

    def session_env(
        self,
        extra: Mapping[str, str] | None = None,
        broker: push_broker.BrokerServer | None = None,
        docker_socket: Path | None = None,
    ) -> dict[str, str]:
        """The environment of an agent session as ``devbench start`` builds it from ``base_env`` and *extra*.

        ``TMPDIR`` is the ``tmp`` directory of the run, where the runtime keeps its network bridge, so the sandbox
        reaches the network while the temp directories are empty views.
        """
        return cli._agent_session_environment(
            {**(extra or {}), **self.base_env}, broker, self.run_root, docker_socket or self.docker_socket
        )

    def policy(
        self,
        *,
        workspace_root: Path,
        checkouts: Sequence[Path],
        staging_root: Path,
        run_dir: Path,
        broker_socket: Path | None,
        env: Mapping[str, str] | None = None,
        docker_socket: Path | None = None,
        daemon_socket: Path | None = None,
        masked: bool = True,
    ) -> dict[str, Any]:
        """The policy ``devbench start`` builds for this world: the product's builder with this run's directory.

        *daemon_socket* is the configured ``agent_docker.daemon_socket``, hidden on top of the default locations.
        With *masked* false the temp directories are not masked: the policy a start would build if it forgot the masks,
        which a proof uses to show that its canary can see a socket.
        """
        return agent_sandbox.build_policy(
            system=platform.system(),
            home=self.home,
            env=env or self.base_env,
            workspace_root=workspace_root,
            checkouts=list(checkouts),
            temp_dir=self.sandbox_tmp,
            allow_write=[],
            staging_root=staging_root,
            run_dir=run_dir,
            broker_socket=broker_socket,
            denied_env_names=[],
            run_root=self.run_root,
            mask_roots=agent_sandbox.mask_roots(os.environ, os.geteuid()) if masked else [],
            docker_socket=docker_socket or self.docker_socket,
            extra_deny_read=agent_sandbox.docker_hidden_paths(self.home, daemon_socket),
        )

    def mount_policy(
        self,
        *,
        workspace_root: Path,
        checkouts: Sequence[Path],
        staging_root: Path,
        run_dir: Path,
        daemon_socket: Path | None = None,
    ) -> docker_proxy.MountPolicy:
        """Where a container started through the proxy of this world may bind from: what ``devbench start`` allows.

        The roots are the workspace, the checkouts and the ``tmp`` directory of the run; the hidden locations of the
        policy and the Docker locations are refused to read, and what the policy write-protects is refused to write.
        """
        return docker_proxy.MountPolicy(
            roots=(
                workspace_root.resolve(),
                *(checkout.resolve() for checkout in checkouts),
                (self.run_root / AGENT_TMP_DIR_NAME).resolve(),
            ),
            deny_read=(
                *agent_sandbox.hidden_read_paths(self.home, self.base_env),
                *agent_sandbox.docker_hidden_paths(self.home, daemon_socket),
            ),
            deny_write=(
                staging_root,
                run_dir,
                workspace_root / OPERATOR_GITLEAKS_RULES_SUBPATH,
                *agent_sandbox.git_config_files(self.home, self.base_env),
            ),
        )

    def readable_world(self, writable: Sequence[str], hidden: Sequence[str], roots: Sequence[str]) -> list[Path]:
        """The entries of this test's directories that the sandbox may read inside the temp directories it hides.

        Those of the test's directory, those of the home when it lies inside one of the masked *roots* (a test may
        move it), and the state directory of the broker and the proxy. A writable path inside a readable root stops the
        runtime from starting (or is made read-only), so an entry that holds a writable path in *writable* is left out
        and its own entries are listed instead, and the bare origin is left out. An entry that is itself a hidden
        location is left out too: ``allowRead`` wins over ``denyRead`` for the same path, while a hidden path deeper
        than a root stays hidden. *hidden* are the hidden locations, not the roots that are masked.
        """
        held = [Path(path).resolve() for path in writable] + [self.bare_origin.bare.resolve()]
        denied = [Path(path).resolve() for path in hidden]

        def listed(directory: Path) -> Iterator[Path]:
            for entry in sorted(directory.iterdir()):
                resolved = entry.resolve()
                if resolved in held or any(path == resolved or path in resolved.parents for path in denied):
                    continue
                if entry.is_dir() and any(resolved in path.parents for path in held):
                    yield from listed(entry)
                else:
                    yield entry

        home = self.home.resolve()
        bases = [self.tmp, *([self.home] if any(Path(root).resolve() in home.parents for root in roots) else [])]
        return list(dict.fromkeys([*(entry for base in bases for entry in listed(base)), isolated_state_home()]))

    def settings(
        self,
        *,
        workspace_root: Path,
        checkouts: Sequence[Path],
        staging_root: Path,
        run_dir: Path,
        broker_socket: Path | None,
        env: Mapping[str, str] | None = None,
        docker_socket: Path | None = None,
        daemon_socket: Path | None = None,
        allowed_domains: Sequence[str] | None = None,
        undenied: Sequence[str] | None = None,
    ) -> Path:
        """Write the file ``srt --settings`` reads: the product's policy as the runtime takes it, plus test-only keys.

        *allowed_domains* defaults to the origin host and the GitHub API hosts, which leaves ``deniedDomains`` of the
        policy as the only refusal. *undenied* are the names taken out of ``deniedDomains``; the default is the origin
        host, because the origin listens on loopback, which the policy denies by name.
        """
        system = platform.system()
        policy = self.policy(
            workspace_root=workspace_root,
            checkouts=checkouts,
            staging_root=staging_root,
            run_dir=run_dir,
            broker_socket=broker_socket,
            env=env,
            docker_socket=docker_socket,
            daemon_socket=daemon_socket,
        )
        origin_host = self.origin.address
        config = sandbox_canary.runtime_settings(
            policy, [origin_host, *GITHUB_API_HOSTS] if allowed_domains is None else allowed_domains
        )
        removed = [origin_host] if undenied is None else list(undenied)
        config["network"]["deniedDomains"] = [
            name for name in config["network"]["deniedDomains"] if name not in removed
        ]
        if system == agent_sandbox.PLATFORM_LINUX:
            config["ripgrep"] = {"command": shutil.which("rg")}
            roots = [str(root) for root in agent_sandbox.mask_roots(os.environ, os.geteuid())]
            hidden = [path for path in config["filesystem"]["denyRead"] if path not in roots]
            world = self.readable_world(config["filesystem"]["allowWrite"], hidden, roots)
            config["filesystem"]["allowRead"] = [str(path) for path in world]
        path = self.tmp / "runtime-settings.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        return path

    def default_settings(
        self,
        env: Mapping[str, str] | None = None,
        *,
        docker_socket: Path | None = None,
        daemon_socket: Path | None = None,
        allowed_domains: Sequence[str] | None = None,
        undenied: Sequence[str] | None = None,
    ) -> Path:
        """Settings for a test without a broker: the clone is the only checkout and the state paths are placeholders."""
        state = isolated_state_home() / "devbench" / "proof"
        return self.settings(
            workspace_root=self.tmp / "ws",
            checkouts=[self.bare_origin.clone],
            staging_root=state / "staging",
            run_dir=state / "run",
            broker_socket=None,
            env=env,
            docker_socket=docker_socket,
            daemon_socket=daemon_socket,
            allowed_domains=allowed_domains,
            undenied=undenied,
        )

    def run(
        self, settings: Path, argv: Sequence[str], *, env: Mapping[str, str], cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        """Run *argv* in the runtime with the settings file *settings*."""
        return run_in_group([str(self.runtime), "--settings", str(settings), *argv], env=env, cwd=cwd)

    def start(
        self, settings: Path, argv: Sequence[str], *, env: Mapping[str, str], cwd: Path
    ) -> contextlib.AbstractContextManager[Running]:
        """Start *argv* in the runtime with the settings file *settings* and hand it to the test while it waits."""
        return start_in_group([str(self.runtime), "--settings", str(settings), *argv], env=env, cwd=cwd)

    def outside_env(self) -> dict[str, str]:
        """The environment of a command run outside the sandbox with the planted home: no proxy, no prompt."""
        return {
            "PATH": os.environ["PATH"],
            "HOME": str(self.home),
            "GIT_TERMINAL_PROMPT": "0",
        }

    def with_padded_counts(self, env: Mapping[str, str]) -> dict[str, str]:
        """*env* with a ``wc`` first on ``PATH`` that pads its output as the ``wc`` of macOS does.

        The probes that count run with it, so a run on any system shows that their counts do not depend on the padding.
        """
        directory = self.tmp / PADDED_WC_DIRECTORY_NAME
        stand_in = directory / "wc"
        stand_in.write_text(f'#!/bin/sh\nprintf "{BSD_WC_PADDING}"\nexec {shutil.which("wc")} "$@"\n', encoding="utf-8")
        stand_in.chmod(0o755)
        return {**env, "PATH": f"{directory}{os.pathsep}{env['PATH']}"}


@contextlib.contextmanager
def a_proof(runtime: Path, tmp_path: Path, bare_origin: BareOrigin) -> Iterator[Proof]:
    """One origin on a free port, a per-run directory with its ``tmp`` and a temporary home, all private to the test."""
    with (
        tempfile.TemporaryDirectory(prefix=HOMES_PREFIX, dir=HOMES_DIRECTORY) as home_parent,
        serve_origin(bare_origin.bare, TOKEN) as origin,
        agent_sandbox.run_directory() as run_root,
    ):
        agent_sandbox.ensure_tmp_directory(run_root)
        yield Proof(runtime, tmp_path, bare_origin, origin, run_root, Path(home_parent))


# ---------------------------------------------------------------------------
# The shared Docker daemon: one proof at a time on the machine, and a bound on the time the real calls take
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def docker_proof_lock() -> Iterator[Path]:
    """Hold the machine-wide lock of the Docker proofs; fail, naming the lock file, when it stays taken.

    The lock is an ``flock`` on a file in the system temp directory. A taken lock is polled, ``LOCK_NB`` and a wait of
    :data:`DOCKER_LOCK_POLL_SECONDS` on an event that nothing sets, for as many polls as fit in
    :data:`DOCKER_LOCK_DEADLINE_SECONDS`: the tests of a file take turns on it under xdist, so the deadline is longer
    than the sum of their own bounds. The wait is the one place of the proofs that waits on time.
    """
    path = Path(tempfile.gettempdir()) / DOCKER_LOCK_FILE_NAME
    with path.open("w") as handle:
        for _ in range(int(DOCKER_LOCK_DEADLINE_SECONDS / DOCKER_LOCK_POLL_SECONDS)):
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                threading.Event().wait(DOCKER_LOCK_POLL_SECONDS)
        else:
            pytest.fail(
                f"another Docker proof held {path} for {DOCKER_LOCK_DEADLINE_SECONDS} s; "
                "wait for it to end or remove the file when no proof runs"
            )
        try:
            yield path
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


class CallBudget:
    """The time the real calls of a file may take together; each call also has a bound of its own.

    ``with budget.call("pull") as bound:`` fails the test when the budget is already spent, and gives the seconds that
    are left as the bound of that call. Only the time inside the block counts, never the wait for the lock.
    """

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.spent = 0.0

    @contextlib.contextmanager
    def call(self, what: str) -> Iterator[float]:
        remaining = self.seconds - self.spent
        if remaining <= 0:
            pytest.fail(f"the real Docker calls of this file used their {self.seconds} s; {what} would be the next")
        started = time.monotonic()
        try:
            yield remaining
        finally:
            self.spent += time.monotonic() - started


def parse_probe(stdout: str) -> dict[str, list[str]]:
    """Group the lines of a probe's output by their first word, each with its padding removed.

    The padding is what the ``wc`` of macOS puts before a count (``'       0'``): a count compares the same on every
    system.
    """
    lines: dict[str, list[str]] = {}
    for line in stdout.splitlines():
        word, _, rest = line.partition(" ")
        lines.setdefault(word, []).append(rest.strip())
    return lines


def walk_for(root: Path, needle: str) -> list[Path]:
    """Every file under *root* whose bytes hold *needle*."""
    encoded = needle.encode()
    return [path for path in root.rglob("*") if path.is_file() and encoded in path.read_bytes()]
