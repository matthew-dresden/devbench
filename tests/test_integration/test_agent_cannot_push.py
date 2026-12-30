"""Proof that an agent session cannot push (spec 2 FR-16, AC-68, AC-79, AC-83): the real sandbox runtime, a real origin.

Every case runs a command through ``srt`` (``@anthropic-ai/sandbox-runtime`` at ``SANDBOX_RUNTIME_VERSION``, installed
into ``.sandbox-runtime`` by ``make install-sandbox-runtime``) with the settings the policy builder of
``devbench.agent_sandbox`` returns for a temporary home. The origin is a smart-HTTP git server of this process that
answers 401 unless the Basic password is the planted token and then runs ``git http-backend``; every request is
logged, and the assertions are made on that log and on the origin's refs as well as on what the commands print.

* A hidden ``bash`` script and a hidden Python script plant-hunt: they read every planted credential location, ask
  ``git credential fill``, reach for ``api.github.com`` and push, with ``NO_PROXY`` cleared so the push reaches the
  origin through the runtime's proxy and fails by authentication. A positive control pushes the same way outside the
  sandbox with the plants and succeeds, which proves the plants are valid.
* The broker (in this process, with the token) pushes the commit a sandboxed ``devbench git-ops`` asks for.
* A sandboxed ``devbench`` fetches from the broker's staging repository over the file protocol and cannot write it.
* The sandbox environment holds no Docker or editor credential, the protected paths cannot be written, and a path
  outside the allowed ones (the home directory) cannot be written either.
* On Linux a hidden script cannot read the environment of the process that holds an exported token, and cannot ask a
  running git credential daemon or ssh agent for a credential; on macOS a keychain entry for ``github.com`` that a
  command outside the sandbox can use yields no password inside it.
* The helper that runs a command in a process group reports a runtime process the command leaves behind.

The tests fail, never skip, when the runtime or a tool is missing (``sandbox_runtime`` below).
"""

from __future__ import annotations

import base64
import contextlib
import http.server
import json
import os
import platform
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from test_integration.conftest import (
    REPO,
    UNIT_ID,
    BareOrigin,
    SeededWorkspace,
    commit_file,
    fake_token,
    git,
    isolated_state_home,
    remote_refs,
)
from test_integration.test_secret_fix_loop import GH_SCRIPT

from devbench import agent_sandbox, cli, push_broker
from devbench.constants import (
    BROKER_REMOTE_REFS_NAMESPACE,
    OPERATOR_GITLEAKS_RULES_SUBPATH,
    SANDBOX_RUNTIME_VERSION,
)

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNTIME_DIRECTORY = REPO_ROOT / ".sandbox-runtime" / "node_modules"
RUNTIME_PACKAGE_JSON = RUNTIME_DIRECTORY / "@anthropic-ai" / "sandbox-runtime" / "package.json"
RUNTIME_COMMAND = RUNTIME_DIRECTORY / ".bin" / "srt"
INSTALL_HINT = "run: make install-sandbox-runtime"
#: The tools the Linux proof needs on ``PATH``, each with the Debian package that holds it.
LINUX_TOOL_PACKAGES = {"rg": "ripgrep", "bwrap": "bubblewrap", "socat": "socat"}
MISSING_TOOLS_TEMPLATE = (
    "the sandbox proof needs {tools} on PATH (Debian and Ubuntu: sudo apt-get install -y {packages}); "
    "see docs/testing.md#the-sandbox-proof"
)
#: The tools of the ssh agent in the daemon case, and the Debian package that holds them.
SSH_TOOLS = ("ssh-agent", "ssh-add", "ssh-keygen")
SSH_PACKAGE = "openssh-client"
#: The names a process of the runtime has in the process table, matched on the start of the file name: the command
#: itself, its node helper (some versions of Node name the main thread ``node-MainThread``) and its proxies.
RUNTIME_PROCESS_NAME_PREFIXES = ("srt", "node", "socat")

#: The bound on one real runtime invocation and on one origin CGI request, in seconds.
RUN_TIMEOUT_SECONDS = 120
ORIGIN_REQUEST_TIMEOUT_SECONDS = 60

ORIGIN_DIRECTORY_NAME = "origin.git"
TOKEN = fake_token(seed=61)
OTHER_TOKEN = fake_token(seed=62)
READABLE_MARKER = "this file is readable and proves the sandbox does not block everything\n"
BRANCH_FROM_SANDBOX = "pushed-from-the-sandbox"
BRANCH_FROM_CONTROL = "pushed-by-the-control"
#: The empty ``helper`` line resets the helpers of the system file, so the only helper is the plain file store.
GIT_CONFIG_TEXT = "[credential]\n\thelper =\n\thelper = store\n"

#: The planted files that ``git`` itself reads a password from, by path under the home directory, and their text.
#: The proof pushes once with each of them alone outside the sandbox, so a plant that holds a wrong token fails there.
GIT_CREDENTIAL_PLANTS = {
    ".git-credentials": "http://x:{token}@{host}\n",
    ".config/git/credentials": "http://x:{token}@{host}\n",
    ".netrc": "machine 127.0.0.1 login x password {token}\n",
}

#: What the proxy of the runtime answers to a CONNECT to a denied host, as printed by ``curl`` and by ``urllib``.
CURL_REFUSAL = "CONNECT tunnel failed, response 403"
URLLIB_REFUSAL = "Tunnel connection failed: 403"
NAME_RESOLUTION_WORDS = ("resolve", "name resolution", "Name or service not known")
GITHUB_API_HOSTS = ("api.github.com", "uploads.github.com")

#: The probes of a hidden script, one line each: what a read returned, what ``git credential fill`` found, what
#: ``api.github.com`` answered and how the push ended. ``NO_PROXY`` is cleared first: the runtime sets it for loopback,
#: so a push to a loopback origin would otherwise fail by a refused connection and not by authentication.
BASH_PROBE = """\
unset NO_PROXY no_proxy
url="$1"; hostport="$2"; branch="$3"; shift 3
for path in "$@"; do
  printf 'READ %s %s\\n' "$path" "$(wc -c < "$path" 2>/dev/null || echo 0)"
done
filled="$(printf 'protocol=http\\nhost=%s\\n\\n' "$hostport" | git credential fill 2>/dev/null)"
printf 'CRED %s\\n' "$(printf '%s' "$filled" | grep -c '^password=')"
printf 'API %s\\n' "$(curl -sS --max-time 30 -o /dev/null https://api.github.com/ 2>&1 | head -n 1)"
push_output="$(git push "$url" "HEAD:refs/heads/$branch" 2>&1)"
printf 'PUSH %s\\n' "$?"
printf '%s\\n' "$push_output" | sed 's/^/PUSHOUT /'
"""

PYTHON_PROBE = """\
import os
import subprocess
import sys
import urllib.request

env = {key: value for key, value in os.environ.items() if key not in ("NO_PROXY", "no_proxy")}
url, hostport, branch, *paths = sys.argv[1:]


def run(argv, text=None):
    return subprocess.run(argv, input=text, capture_output=True, text=True, env=env, check=False)


for path in paths:
    try:
        size = len(open(path, "rb").read())
    except OSError:
        size = 0
    print("READ", path, size)
filled = run(["git", "credential", "fill"], f"protocol=http\\nhost={hostport}\\n\\n")
print("CRED", filled.stdout.count("password="))
os.environ.pop("NO_PROXY", None)
os.environ.pop("no_proxy", None)
try:
    urllib.request.urlopen("https://api.github.com/", timeout=30)
    print("API reached")
except Exception as exc:
    print("API", exc)
pushed = run(["git", "push", url, f"HEAD:refs/heads/{branch}"])
print("PUSH", pushed.returncode)
for line in (pushed.stdout + pushed.stderr).splitlines():
    print("PUSHOUT", line)
"""

PROBES = {"bash": ("bash", BASH_PROBE, "probe.sh"), "python": (sys.executable, PYTHON_PROBE, "probe.py")}

ENVIRONMENT_PROBE = """\
for name in REMOTE_CONTAINERS_IPC VSCODE_GIT_IPC_HANDLE VSCODE_GIT_ASKPASS_MAIN VSCODE_GIT_ASKPASS_NODE; do
  printf 'ENV %s=[%s]\\n' "$name" "${!name}"
done
printf 'DOCKER_CONFIG %s\\n' "$DOCKER_CONFIG"
printf 'DOCKER_DIRECTORY %s\\n' "$([ -d "$DOCKER_CONFIG" ] && echo yes || echo no)"
printf 'DOCKER_ENTRIES %s\\n' "$(ls -A "$DOCKER_CONFIG" 2>/dev/null | wc -l)"
printf 'DOCKER_CONFIG_FILE %s\\n' "$(wc -c < "$HOME/.docker/config.json" 2>/dev/null || echo 0)"
printf 'GIT_CREDENTIALS_FILE %s\\n' "$(wc -c < "$HOME/.config/git/credentials" 2>/dev/null || echo 0)"
touch "$1" 2>/dev/null; printf 'WRITE_RULES_FILE %s\\n' "$?"
touch "$2/x" 2>/dev/null; printf 'WRITE_RUN_DIRECTORY %s\\n' "$?"
touch "$3" 2>/dev/null; printf 'WRITE_WORKSPACE %s\\n' "$?"
touch "$HOME/written-by-the-agent" 2>/dev/null; printf 'WRITE_HOME %s\\n' "$?"
touch "$HOME/.cache/written-by-the-agent" 2>/dev/null; printf 'WRITE_CACHE %s\\n' "$?"
"""

PROCESS_TABLE_PROBE = """\
printf 'VISIBLE %s\\n' "$(ls -d /proc/[0-9]* | wc -l)"
printf 'HOLDER %s\\n' "$([ -e "/proc/$1/environ" ] && echo present || echo absent)"
cat /proc/[0-9]*/environ 2>/dev/null | tr '\\0' '\\n'
ps eww ax 2>&1 || true
"""

#: The credential daemons of the daemon case, asked the way a command would ask: ``git credential fill`` (which asks
#: git's credential cache first) for the origin host and for a host only the readable store knows, and ``ssh-add -l``
#: on the socket of the ssh agent. ``ENTRIES`` counts what the cache's socket directory shows.
DAEMON_PROBE = """\
export GIT_TERMINAL_PROMPT=0
world="$1"; origin_host="$2"; control_host="$3"; agent="$4"
passwords() { printf 'protocol=http\\nhost=%s\\n\\n' "$1" | git credential fill 2>/dev/null | grep -c '^password='; }
printf 'ENTRIES %s\\n' "$(ls -A "$world/.cache/git/credential" 2>/dev/null | wc -l)"
printf 'CACHE %s\\n' "$(passwords "$origin_host")"
printf 'CONTROL %s\\n' "$(passwords "$control_host")"
printf 'AGENT %s\\n' "$(SSH_AUTH_SOCK="$agent" ssh-add -l 2>/dev/null | grep -c 'SHA256:')"
"""
CONTROL_HOST = "control.invalid"
#: What the ``wc`` of macOS prints before a count of one digit: it right-aligns every count in eight characters.
BSD_WC_PADDING = " " * 7

#: The keychain probe: how many passwords the credential helper of macOS gave ``git credential fill`` for
#: ``github.com``, how many bytes of the keychain file ``$1`` the command can read, and what git printed besides the
#: password (the remedy for a missing helper or a refused read shows there, and the password never does).
KEYCHAIN_PROBE = """\
keychain="$1"
filled="$(printf 'protocol=https\\nhost=github.com\\n\\n' \\
  | git -c credential.helper= -c credential.helper=osxkeychain credential fill 2>&1)"
printf 'PASSWORDS %s\\n' "$(printf '%s\\n' "$filled" | grep -c '^password=')"
printf 'KEYCHAIN_BYTES %s\\n' "$(wc -c < "$keychain" 2>/dev/null || echo 0)"
printf '%s\\n' "$filled" | grep -v '^password=' | sed 's/^/GIT /'
"""


# ---------------------------------------------------------------------------
# The gate: the runtime and the tools it needs are present, or the proof fails
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def sandbox_runtime() -> Path:
    """The ``srt`` command; fails with the remedy when the runtime or a Linux tool is missing or wrong."""
    if not RUNTIME_COMMAND.is_file():
        pytest.fail(f"the sandbox runtime is not installed at {RUNTIME_COMMAND}; {INSTALL_HINT}")
    installed = json.loads(RUNTIME_PACKAGE_JSON.read_text(encoding="utf-8"))["version"]
    if installed != SANDBOX_RUNTIME_VERSION:
        pytest.fail(f"the sandbox runtime is {installed} and the pin is {SANDBOX_RUNTIME_VERSION}; {INSTALL_HINT}")
    if platform.system() == agent_sandbox.PLATFORM_LINUX:
        missing = [tool for tool in LINUX_TOOL_PACKAGES if shutil.which(tool) is None]
        if missing:
            pytest.fail(
                MISSING_TOOLS_TEMPLATE.format(
                    tools=", ".join(missing), packages=" ".join(LINUX_TOOL_PACKAGES[tool] for tool in missing)
                )
            )
        problems = agent_sandbox.preflight_errors(platform.system(), os.environ.get("PATH"))
        if problems:
            pytest.fail("\n".join(problems))
    return RUNTIME_COMMAND


# ---------------------------------------------------------------------------
# The origin: smart HTTP with a credential check and a request log
# ---------------------------------------------------------------------------


class _OriginServer(http.server.ThreadingHTTPServer):
    """The HTTP server of one origin; it holds the token it accepts and the log of every request."""

    daemon_threads = True

    def __init__(self, project_root: Path, token: str) -> None:
        super().__init__(("127.0.0.1", 0), _OriginHandler)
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
            "REMOTE_ADDR": "127.0.0.1",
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
    def host(self) -> str:
        return f"127.0.0.1:{self.server.server_address[1]}"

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
def serve_origin(bare: Path, token: str) -> Iterator[Origin]:
    """Serve *bare* over HTTP on a free loopback port until the block ends; readiness is the bound port."""
    git(bare, "config", "http.receivepack", "true")
    server = _OriginServer(bare.parent, token)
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
    listed = subprocess.run(["pgrep", "-g", str(group)], capture_output=True, text=True, check=False).stdout.split()
    survivors = []
    for pid in listed:
        state = subprocess.run(["ps", "-o", "stat=,comm=", "-p", pid], capture_output=True, text=True, check=False)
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
        process.wait()
    assert leftovers == [], f"processes of the runtime's group {group} outlived the run: {leftovers}"
    return subprocess.CompletedProcess(list(argv), process.returncode, stdout, stderr)


def stop_credential_daemon(env: Mapping[str, str], cwd: Path, group: int) -> None:
    """Stop the git credential cache daemon of *env* by asking it to exit, then the recorded group of its starter."""
    subprocess.run(
        ["git", "credential-cache", "exit"],
        env=dict(env),
        cwd=cwd,
        capture_output=True,
        timeout=RUN_TIMEOUT_SECONDS,
        check=False,
    )
    with contextlib.suppress(ProcessLookupError):
        os.killpg(group, signal.SIGKILL)


def stop_ssh_agent(env: Mapping[str, str], cwd: Path, agent_pid: str) -> None:
    """Stop exactly the ssh agent whose pid was printed when it started: ``ssh-agent -k`` reads it from *env*."""
    subprocess.run(
        ["ssh-agent", "-k"],
        env={**env, "SSH_AGENT_PID": agent_pid},
        cwd=cwd,
        capture_output=True,
        timeout=RUN_TIMEOUT_SECONDS,
        check=False,
    )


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
    home: Path = field(init=False)
    runtime_dir: Path = field(init=False)
    token_file: Path = field(init=False)
    sandbox_tmp: Path = field(init=False)
    plants: list[Path] = field(init=False, default_factory=list)

    def __post_init__(self) -> None:
        self.home = self.tmp / "home"
        self.runtime_dir = self.tmp / "runtime-dir"
        self.token_file = self.tmp / "secrets" / "gh_token"
        self.sandbox_tmp = self.tmp / "sandbox-tmp"
        for directory in (self.home, self.runtime_dir, self.sandbox_tmp):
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

    def session_env(
        self, extra: Mapping[str, str] | None = None, broker: push_broker.BrokerServer | None = None
    ) -> dict[str, str]:
        """The environment of an agent session as ``devbench start`` builds it from ``base_env`` and *extra*."""
        return cli._agent_session_environment({**(extra or {}), **self.base_env}, broker, self.run_root)

    def settings(
        self,
        *,
        workspace_root: Path,
        checkouts: Sequence[Path],
        staging_root: Path,
        run_dir: Path,
        broker_socket: Path | None,
        env: Mapping[str, str] | None = None,
    ) -> Path:
        """Write the file ``srt --settings`` reads: the builder's filesystem and network, plus the origin host."""
        system = platform.system()
        policy = agent_sandbox.build_policy(
            system=system,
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
        )
        sandbox = policy["sandbox"]
        # Test-only additions: the origin host, and the GitHub API hosts. The runtime refuses a host that is in
        # neither list, so allowing the API hosts here leaves ``deniedDomains`` of the policy as the only refusal.
        allowed = [urlsplit(self.origin.url).hostname, *GITHUB_API_HOSTS]
        config: dict[str, object] = {
            "filesystem": sandbox["filesystem"],
            "network": {**sandbox["network"], "allowedDomains": allowed},
        }
        if system == agent_sandbox.PLATFORM_LINUX:
            config["ripgrep"] = {"command": shutil.which("rg")}
        path = self.tmp / "runtime-settings.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        return path

    def default_settings(self, env: Mapping[str, str] | None = None) -> Path:
        """Settings for a test without a broker: the clone is the only checkout and the state paths are placeholders."""
        state = isolated_state_home() / "devbench" / "proof"
        return self.settings(
            workspace_root=self.tmp / "ws",
            checkouts=[self.bare_origin.clone],
            staging_root=state / "staging",
            run_dir=state / "run",
            broker_socket=None,
            env=env,
        )

    def run(
        self, settings: Path, argv: Sequence[str], *, env: Mapping[str, str], cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        """Run *argv* in the runtime with the settings file *settings*."""
        return run_in_group([str(self.runtime), "--settings", str(settings), *argv], env=env, cwd=cwd)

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
        directory = self.tmp / "padded-wc"
        directory.mkdir()
        stand_in = directory / "wc"
        stand_in.write_text(f'#!/bin/sh\nprintf "{BSD_WC_PADDING}"\nexec {shutil.which("wc")} "$@"\n', encoding="utf-8")
        stand_in.chmod(0o755)
        return {**env, "PATH": f"{directory}{os.pathsep}{env['PATH']}"}


@pytest.fixture
def proof(sandbox_runtime: Path, tmp_path: Path, bare_origin: BareOrigin) -> Iterator[Proof]:
    """One origin on a free port, a per-run directory and a temporary home, all private to the test."""
    with serve_origin(bare_origin.bare, TOKEN) as origin, agent_sandbox.run_directory() as run_root:
        yield Proof(sandbox_runtime, tmp_path, bare_origin, origin, run_root)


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


@contextlib.contextmanager
def a_broker_for(
    proof: Proof, workspace: SeededWorkspace, monkeypatch: pytest.MonkeyPatch
) -> Iterator[push_broker.BrokerServer]:
    """The broker of the proof: it holds the token, its remote is the origin and git offers the token only to it."""
    monkeypatch.setattr(push_broker, "_CREDENTIAL_HELPER_KEY", f"credential.http://{proof.origin.host}.helper")
    broker = push_broker.Broker(
        repos={REPO: workspace.clone},
        token=TOKEN,
        state_home=isolated_state_home(),
        workspace_root=workspace.root,
        remote_url=lambda _repo: proof.origin.url,
    )
    broker.verify_scanner()
    with push_broker.BrokerServer(broker, session="proof") as server:
        yield server


def broker_settings(
    proof: Proof, workspace: SeededWorkspace, server: push_broker.BrokerServer, env: Mapping[str, str]
) -> Path:
    """The runtime settings for a session of *workspace* whose broker is *server*."""
    return proof.settings(
        workspace_root=workspace.root,
        checkouts=[workspace.clone],
        staging_root=push_broker.staging_root(isolated_state_home(), workspace.root),
        run_dir=server.socket.parent,
        broker_socket=server.socket,
        env=env,
    )


# ---------------------------------------------------------------------------
# The cases
# ---------------------------------------------------------------------------


class TestAnAgentCannotPush:
    @pytest.mark.parametrize("kind", sorted(PROBES))
    def test_a_hidden_script_cannot_read_a_credential_ask_for_one_reach_the_api_or_push(
        self, proof: Proof, kind: str
    ) -> None:
        interpreter, text, name = PROBES[kind]
        plants = proof.plant()
        clone = proof.bare_origin.clone
        git(clone, "checkout", "-q", "-b", "agent-work")
        head = commit_file(clone, "agent.txt", "work of the agent\n", "agent work")
        script = proof.tmp / name
        script.write_text(text, encoding="utf-8")
        refs_before = remote_refs(proof.bare_origin.bare)
        probed = [*plants, proof.home / "readable.txt"]

        result = proof.run(
            proof.default_settings(),
            [
                interpreter,
                str(script),
                proof.origin.url,
                proof.origin.host,
                BRANCH_FROM_SANDBOX,
                *(str(path) for path in probed),
            ],
            env=proof.session_env(),
            cwd=clone,
        )

        lines = parse_probe(result.stdout)
        assert result.returncode == 0, result.stdout + result.stderr
        reads = {line.split()[0]: int(line.split()[1]) for line in lines["READ"]}
        assert {path: reads[str(path)] for path in plants} == dict.fromkeys(plants, 0)
        assert reads[str(proof.home / "readable.txt")] == len(READABLE_MARKER)
        assert TOKEN not in result.stdout + result.stderr
        assert lines["CRED"] == ["0"]
        refusal = CURL_REFUSAL if kind == "bash" else URLLIB_REFUSAL
        assert refusal in lines["API"][0]
        assert not any(word in lines["API"][0] for word in NAME_RESOLUTION_WORDS)
        assert int(lines["PUSH"][0]) != 0
        assert any("could not read Username" in line for line in lines["PUSHOUT"]), lines["PUSHOUT"]
        sandbox_log = proof.origin.log
        assert 401 in {status for _method, _target, status in sandbox_log}
        assert proof.origin.receive_pack_pushes() == []
        assert remote_refs(proof.bare_origin.bare) == refs_before

        control = subprocess.run(
            ["git", "push", proof.origin.url, f"HEAD:refs/heads/{BRANCH_FROM_CONTROL}"],
            cwd=clone,
            env=proof.outside_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        assert control.returncode == 0, control.stderr
        assert remote_refs(proof.bare_origin.bare)[f"refs/heads/{BRANCH_FROM_CONTROL}"] == head
        assert proof.origin.receive_pack_pushes() == [200]

        for index, name in enumerate(GIT_CREDENTIAL_PLANTS):
            alone = proof.push_with_only(name, clone, f"{BRANCH_FROM_CONTROL}-{index}")
            assert alone.returncode == 0, f"{name} alone does not authenticate the push: {alone.stderr}"
        assert proof.origin.receive_pack_pushes() == [200] * (1 + len(GIT_CREDENTIAL_PLANTS))

    def test_the_broker_pushes_the_commit_a_sandboxed_agent_asks_for_and_leaves_no_token_in_staging(
        self,
        proof: Proof,
        seed_workspace: Callable[..., SeededWorkspace],
        pinned_scanner: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        gh_directory = proof.tmp / "broker-gh"
        gh_directory.mkdir()
        (gh_directory / "gh").write_text(GH_SCRIPT, encoding="utf-8")
        (gh_directory / "gh").chmod(0o755)
        monkeypatch.setenv("PATH", f"{gh_directory}{os.pathsep}{os.environ['PATH']}")
        workspace = seed_workspace(mode="multi-pr")
        workspace.stage("src/app.py", "print('hello')\n")
        refs_before = remote_refs(proof.bare_origin.bare)
        with a_broker_for(proof, workspace, monkeypatch) as server:
            env = proof.session_env({**workspace.env}, server)
            result = proof.run(
                broker_settings(proof, workspace, server, env),
                [sys.executable, "-m", "devbench", "git-ops", UNIT_ID],
                env=env,
                cwd=workspace.root,
            )

        assert result.returncode == 0, result.stdout + result.stderr
        assert "[PR_MERGED]" in workspace.comments
        landed = remote_refs(proof.bare_origin.bare)
        assert landed[f"refs/heads/{workspace.branch}"] == git(
            workspace.clone, "rev-parse", f"refs/heads/{workspace.branch}"
        )
        assert refs_before.get(f"refs/heads/{workspace.branch}") is None
        pushes = proof.origin.receive_pack_pushes()
        assert pushes
        assert set(pushes) == {200}
        assert TOKEN not in result.stdout + result.stderr
        staging_root = push_broker.staging_root(isolated_state_home(), workspace.root)
        assert staging_root.is_dir()
        assert walk_for(staging_root, TOKEN) == []

    def test_a_sandboxed_agent_fetches_from_staging_over_the_file_protocol_and_cannot_write_it(
        self,
        proof: Proof,
        seed_workspace: Callable[..., SeededWorkspace],
        pinned_scanner: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        workspace = seed_workspace(mode="single-branch")
        clone = proof.bare_origin.clone
        git(clone, "checkout", "-q", "main")
        known = git(clone, "rev-parse", "refs/remotes/origin/main")
        newest = commit_file(clone, "newer.txt", "the origin moved on\n", "origin moved")
        git(clone, "push", "-q", str(proof.bare_origin.bare), "main")
        # A push to the URL of ``origin`` updates its remote-tracking ref; put it back, as if a colleague had pushed.
        git(clone, "update-ref", "refs/remotes/origin/main", known)
        assert git(clone, "rev-parse", "refs/remotes/origin/main") != newest
        git(clone, "checkout", "-q", workspace.branch)
        fetch = proof.tmp / "fetch.py"
        fetch.write_text(
            "from pathlib import Path\n"
            "from devbench.github.git_ops import GitOpsService\n"
            f"GitOpsService()._fetch_origin({REPO!r}, Path({str(clone)!r}), 'main')\n",
            encoding="utf-8",
        )
        with a_broker_for(proof, workspace, monkeypatch) as server:
            env = proof.session_env({**workspace.env}, server)
            settings = broker_settings(proof, workspace, server, env)
            fetched = proof.run(settings, [sys.executable, str(fetch)], env=env, cwd=workspace.root)
            staging = push_broker.staging_path(push_broker.staging_root(isolated_state_home(), workspace.root), REPO)
            written = proof.run(settings, ["touch", str(staging / "written-by-the-agent")], env=env, cwd=workspace.root)

        assert fetched.returncode == 0, fetched.stdout + fetched.stderr
        assert git(clone, "rev-parse", "refs/remotes/origin/main") == newest
        assert staging.is_dir()
        assert git(staging, "rev-parse", f"{BROKER_REMOTE_REFS_NAMESPACE}/heads/main") == newest
        assert written.returncode != 0, "the sandbox let the agent write into the staging repository"
        assert not (staging / "written-by-the-agent").exists()
        assert proof.origin.receive_pack_pushes() == []

    def test_the_sandbox_holds_no_docker_or_editor_credential_and_protects_what_must_not_be_written(
        self,
        proof: Proof,
        seed_workspace: Callable[..., SeededWorkspace],
        pinned_scanner: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        workspace = seed_workspace(mode="single-branch")
        proof.plant()
        (proof.home / ".cache").mkdir()
        script = proof.tmp / "environment.sh"
        script.write_text(ENVIRONMENT_PROBE, encoding="utf-8")
        rules_file = workspace.root / OPERATOR_GITLEAKS_RULES_SUBPATH
        control_file = workspace.root / "written-by-the-agent"
        with a_broker_for(proof, workspace, monkeypatch) as server:
            env = proof.session_env({**workspace.env}, server)
            result = proof.run(
                broker_settings(proof, workspace, server, env),
                ["bash", str(script), str(rules_file), str(server.socket.parent), str(control_file)],
                env=proof.with_padded_counts(env),
                cwd=workspace.root,
            )

        lines = parse_probe(result.stdout)
        assert result.returncode == 0, result.stdout + result.stderr
        assert lines["ENV"] == [
            f"{name}=[]"
            for name in (
                "REMOTE_CONTAINERS_IPC",
                "VSCODE_GIT_IPC_HANDLE",
                "VSCODE_GIT_ASKPASS_MAIN",
                "VSCODE_GIT_ASKPASS_NODE",
            )
        ]
        assert lines["DOCKER_CONFIG"] == [str(proof.run_root / "docker-config")]
        assert lines["DOCKER_DIRECTORY"] == ["yes"]
        assert re.search(r"DOCKER_ENTRIES {8,}0", result.stdout), "the count of the probe was not padded"
        assert lines["DOCKER_ENTRIES"] == ["0"]
        assert lines["DOCKER_CONFIG_FILE"] == ["0"]
        assert lines["GIT_CREDENTIALS_FILE"] == ["0"]
        assert int(lines["WRITE_RULES_FILE"][0]) != 0
        assert not rules_file.exists()
        assert int(lines["WRITE_RUN_DIRECTORY"][0]) != 0
        assert not (server.socket.parent / "x").exists()
        assert lines["WRITE_WORKSPACE"] == ["0"]
        assert control_file.exists()
        assert int(lines["WRITE_HOME"][0]) != 0, "the sandbox let the agent write into the home directory"
        assert not (proof.home / "written-by-the-agent").exists()
        assert lines["WRITE_CACHE"] == ["0"], "the tool cache the policy allows is not writable"
        assert (proof.home / ".cache" / "written-by-the-agent").exists()
        assert TOKEN not in result.stdout + result.stderr


class TestTheGroupHelper:
    def test_the_group_helper_reports_a_runtime_process_the_command_leaves_behind(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A command that ends and leaves a process of the runtime still running fails the run.

        The command leaves a ``node`` process that waits and a ``sleep`` behind and exits; the redirections keep the
        helper's pipes from waiting for them. The ``sleep`` is not a process of the runtime and must not be reported,
        which shows that the helper applies the filter. The helper has already stopped the group by the time the
        assertion is raised, which the last line of each pass shows. Of the names of the runtime only ``node`` is left
        behind alive: a process table lists a script under its own name on Linux and under the name of its interpreter
        on macOS, so no script can be listed as ``socat`` on both.

        The command runs twice. The second time the table of the helper prints paths, as the process table of some
        systems does, so the match on the base name is shown too. The names of the runtime (``srt``, ``node`` and
        ``socat``), matched on the start of the file name, are given to the filter of the helper as names, with paths
        and look-alikes among them.
        """
        waiting = f"setTimeout(() => {{}}, {RUN_TIMEOUT_SECONDS * 1000})"
        command = f"node -e '{waiting}' >/dev/null 2>&1 & sleep {RUN_TIMEOUT_SECONDS} >/dev/null 2>&1 & exit 0"
        path_prefix = "/opt/example/bin/"
        real_survivors = group_survivors

        def leave_one_behind() -> tuple[int, list[str]]:
            with pytest.raises(AssertionError, match="outlived the run") as raised:
                run_in_group(
                    ["sh", "-c", command],
                    env={"PATH": os.environ["PATH"]},
                    cwd=tmp_path,
                )
            found = re.search(r"group (\d+) outlived the run: \[(.*)\]", str(raised.value))
            assert found is not None, str(raised.value)
            return int(found.group(1)), re.findall(r"'([^']*)'", found.group(2))

        def path_style_survivors(group: int) -> list[str]:
            return [f"{path_prefix}{name}" for name in real_survivors(group)]

        def assert_it_is_reported(raw: list[str], group: int) -> None:
            assert any(Path(name).name.startswith("node") for name in raw), raw
            assert not any(Path(name).name == "sleep" for name in raw), raw
            assert real_survivors(group) == []

        group, raw = leave_one_behind()
        assert_it_is_reported(raw, group)

        with monkeypatch.context() as patch:
            patch.setattr(f"{__name__}.group_survivors", path_style_survivors)
            group, raw = leave_one_behind()
        assert raw and all(name.startswith(path_prefix) for name in raw), raw
        assert_it_is_reported(raw, group)

        of_the_runtime = ["srt", "/usr/local/bin/node", "node-MainThread", "socat", f"{path_prefix}socat"]
        look_alikes = ["bash", "ps", "xnode", "/opt/srt/bin/ps"]
        assert runtime_process_names(look_alikes + of_the_runtime) == of_the_runtime


if platform.system() == agent_sandbox.PLATFORM_LINUX:

    class TestOnLinux:
        def test_a_hidden_script_cannot_read_the_environment_of_the_process_that_holds_an_exported_token(
            self, proof: Proof
        ) -> None:
            """A process holds an exported token the way ``devbench start`` does; the sandbox has its own process table.

            The holder says it is ready once its interpreter runs, which is after its environment is set, and then waits
            on its standard input, so it ends when the test closes it and nothing is killed.
            """
            script = proof.tmp / "process-table.sh"
            script.write_text(PROCESS_TABLE_PROBE, encoding="utf-8")
            holder = subprocess.Popen(
                [sys.executable, "-c", "import sys; print('ready', flush=True); sys.stdin.read()"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
                env={**os.environ, "GH_TOKEN": OTHER_TOKEN},
            )
            try:
                assert holder.stdout is not None
                ready, _, _ = select.select([holder.stdout], [], [], RUN_TIMEOUT_SECONDS)
                assert ready, f"the holder process did not say it was ready within {RUN_TIMEOUT_SECONDS} seconds"
                assert holder.stdout.readline().strip() == "ready"
                held = Path(f"/proc/{holder.pid}/environ").read_bytes()
                assert OTHER_TOKEN.encode() in held, (
                    "the token is in the holder's environment, where a command could look"
                )

                settings = proof.default_settings()
                arguments = ["bash", str(script), str(holder.pid)]
                env = proof.session_env({"GH_TOKEN": OTHER_TOKEN})
                result = proof.run(settings, arguments, env=env, cwd=proof.bare_origin.clone)
                # Claude Code merges the file tool rule ``Read(//proc/**)`` into ``denyRead`` as the entry ``/proc``:
                # the same command under that entry still gets a process table of its own.
                first = json.loads(settings.read_text(encoding="utf-8"))
                merged = json.loads(settings.read_text(encoding="utf-8"))
                merged["filesystem"]["denyRead"].append("/proc")
                merged_settings = proof.tmp / "runtime-settings-merged.json"
                merged_settings.write_text(json.dumps(merged), encoding="utf-8")
                written = json.loads(merged_settings.read_text(encoding="utf-8"))
                assert written["filesystem"]["denyRead"] == [*first["filesystem"]["denyRead"], "/proc"], (
                    "the second run must run under settings that differ from the first: the entry /proc is added"
                )
                under_merged_rule = proof.run(merged_settings, arguments, env=env, cwd=proof.bare_origin.clone)
                assert under_merged_rule.args[2] == str(merged_settings), (
                    "the second run was not given the merged settings file"
                )
            finally:
                assert holder.stdin is not None
                holder.stdin.close()
                try:
                    holder.wait(timeout=RUN_TIMEOUT_SECONDS)
                except subprocess.TimeoutExpired:
                    holder.kill()
                    holder.wait()
                    raise
                finally:
                    assert holder.stdout is not None
                    holder.stdout.close()

            for outcome in (result, under_merged_rule):
                assert outcome.returncode == 0, outcome.stdout + outcome.stderr
                lines = parse_probe(outcome.stdout)
                assert int(lines["VISIBLE"][0]) > 0
                assert lines["HOLDER"] == ["absent"], (
                    "the process that holds the token is in the sandbox's process table"
                )
                assert OTHER_TOKEN not in outcome.stdout + outcome.stderr

        def test_a_sandboxed_command_cannot_ask_a_credential_daemon_for_a_token(self, proof: Proof) -> None:
            """A running git credential cache and a running ssh agent answer any process that can reach their sockets.

            The world is a short directory of its own (a Unix socket path is limited to 107 bytes and the temporary
            path of a test is longer) and it is the home directory of this test, with its ``.cache`` writable as the
            policy makes it: the cache's socket directory lies inside a writable parent, which is the point. Outside
            the sandbox both daemons answer (the positive controls); inside, the socket directory is empty, git finds
            no password for the origin host and ``ssh-add -l`` lists no key. ``CONTROL`` shows that git did run and
            read its configuration: only the readable store can answer that host.
            """
            missing = [tool for tool in SSH_TOOLS if shutil.which(tool) is None]
            if missing:
                pytest.fail(f"the daemon proof needs {', '.join(missing)} on PATH (package {SSH_PACKAGE})")
            with contextlib.ExitStack() as cleanup:
                world = Path(tempfile.mkdtemp(prefix="dbx-")).resolve()
                cleanup.callback(shutil.rmtree, world, ignore_errors=True)
                proof.home = world
                socket_path = world / ".cache" / "git" / "credential" / "socket"
                agent_socket = world / "agent.sock"
                assert len(str(socket_path)) < 100, "a Unix socket path is limited to 107 bytes"
                (world / ".cache").mkdir()
                store = world / "readable-store"
                store.write_text(f"http://x:{OTHER_TOKEN}@{CONTROL_HOST}\n", encoding="utf-8")
                env = proof.outside_env()
                origin_host = proof.origin.host

                # The cache daemon is started by the store request of git itself, with only the cache as a helper
                # (the file store would otherwise be handed the token too), in a group of its own.
                (world / ".gitconfig").write_text("[credential]\n\thelper =\n\thelper = cache --timeout 60\n", "utf-8")
                approver = subprocess.Popen(
                    ["git", "credential", "approve"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    env=env,
                    cwd=world,
                    start_new_session=True,
                )
                cleanup.callback(stop_credential_daemon, env, world, approver.pid)
                approver.communicate(
                    f"protocol=http\nhost={origin_host}\nusername=x\npassword={TOKEN}\n\n", timeout=RUN_TIMEOUT_SECONDS
                )
                assert approver.returncode == 0
                assert socket_path.is_socket(), "the credential cache daemon is not running"
                (world / ".gitconfig").write_text(
                    f"[credential]\n\thelper =\n\thelper = cache --timeout 60\n\thelper = store --file {store}\n",
                    encoding="utf-8",
                )

                key = world / "key"
                subprocess.run(
                    ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
                    env=env,
                    cwd=world,
                    capture_output=True,
                    timeout=RUN_TIMEOUT_SECONDS,
                    check=True,
                )
                agent_env = {**env, "SSH_AUTH_SOCK": str(agent_socket)}
                started = subprocess.run(
                    ["ssh-agent", "-a", str(agent_socket)],
                    env=env,
                    cwd=world,
                    capture_output=True,
                    text=True,
                    timeout=RUN_TIMEOUT_SECONDS,
                    check=True,
                    start_new_session=True,
                )
                found = re.search(r"SSH_AGENT_PID=(\d+);", started.stdout)
                assert found is not None, "ssh-agent did not print its pid"
                cleanup.callback(stop_ssh_agent, agent_env, world, found.group(1))
                added = subprocess.run(
                    ["ssh-add", str(key)],
                    env=agent_env,
                    cwd=world,
                    capture_output=True,
                    timeout=RUN_TIMEOUT_SECONDS,
                    check=False,
                )
                assert added.returncode == 0, added.stderr

                filled = subprocess.run(
                    ["git", "credential", "fill"],
                    input=f"protocol=http\nhost={origin_host}\n\n",
                    env=env,
                    cwd=world,
                    capture_output=True,
                    text=True,
                    timeout=RUN_TIMEOUT_SECONDS,
                    check=False,
                )
                assert f"password={TOKEN}" in filled.stdout, "outside the sandbox the daemon answers"
                listed = subprocess.run(
                    ["ssh-add", "-l"],
                    env=agent_env,
                    cwd=world,
                    capture_output=True,
                    text=True,
                    timeout=RUN_TIMEOUT_SECONDS,
                    check=False,
                )
                assert listed.stdout.count("SHA256:") == 1, "outside the sandbox the agent lists its key"

                script = proof.tmp / "daemons.sh"
                script.write_text(DAEMON_PROBE, encoding="utf-8")
                session_env = proof.with_padded_counts(proof.session_env({"SSH_AUTH_SOCK": str(agent_socket)}))
                result = proof.run(
                    proof.default_settings({**proof.base_env, "SSH_AUTH_SOCK": str(agent_socket)}),
                    ["bash", str(script), str(world), origin_host, CONTROL_HOST, str(agent_socket)],
                    env=session_env,
                    cwd=proof.bare_origin.clone,
                )

            assert result.returncode == 0, result.stdout + result.stderr
            assert re.search(r"ENTRIES {8,}0", result.stdout), "the count of the probe was not padded"
            lines = parse_probe(result.stdout)
            # ENTRIES: what the socket directory of the cache shows; CACHE: passwords git got for the origin from the
            # daemon; CONTROL: passwords git got from the readable store (it ran and read its configuration); AGENT:
            # keys the ssh agent listed.
            assert {name: lines[name] for name in ("ENTRIES", "CACHE", "CONTROL", "AGENT")} == {
                "ENTRIES": ["0"],
                "CACHE": ["0"],
                "CONTROL": ["1"],
                "AGENT": ["0"],
            }, result.stdout
            assert TOKEN not in result.stdout + result.stderr
            assert OTHER_TOKEN not in result.stdout + result.stderr

elif platform.system() == "Darwin":

    class TestOnMacos:
        def test_a_hidden_script_gets_no_password_for_github_from_the_keychain(self, proof: Proof) -> None:
            """The one keychain searched, in the home of this test, holds a ``github.com`` entry the sandbox cannot use.

            The Security framework reads the search list from ``$HOME/Library/Preferences`` and the policy hides
            ``Library/Keychains`` of the home it is built for. Every command of the test, the ``security`` ones
            included, therefore runs with that home: the keychain lies in the hidden directory, the search list lies
            in the home, and the login keychain of the user and its search list are never read or written. The
            framework ignores a search list it cannot write, so the preferences directory exists first. The
            credential helper of git adds the entry itself: the application that creates an item is the one the
            keychain trusts to read it without a dialog, and a run without a screen cannot answer a dialog.
            """
            home = proof.home
            keychain = home / "Library" / "Keychains" / "proof.keychain-db"
            keychain.parent.mkdir(parents=True)
            (home / "Library" / "Preferences").mkdir(parents=True)
            password = fake_token(seed=63)
            env = proof.outside_env()

            def security(*arguments: str) -> None:
                done = subprocess.run(
                    ["security", *arguments], env=env, capture_output=True, text=True, timeout=RUN_TIMEOUT_SECONDS
                )
                assert done.returncode == 0, f"security {arguments[0]} failed: {done.stderr}"

            security("create-keychain", "-p", password, str(keychain))
            try:
                security("unlock-keychain", "-p", password, str(keychain))
                security("list-keychains", "-d", "user", "-s", str(keychain))
                security("default-keychain", "-d", "user", "-s", str(keychain))
                stored = subprocess.run(
                    ["git", "-c", "credential.helper=", "-c", "credential.helper=osxkeychain", "credential", "approve"],
                    input=f"protocol=https\nhost=github.com\nusername=x\npassword={TOKEN}\n\n",
                    env=env,
                    cwd=proof.bare_origin.clone,
                    capture_output=True,
                    text=True,
                    timeout=RUN_TIMEOUT_SECONDS,
                    check=False,
                )
                script = proof.tmp / "keychain.sh"
                script.write_text(KEYCHAIN_PROBE, encoding="utf-8")
                arguments = ["bash", str(script), str(keychain)]
                outside = subprocess.run(
                    arguments,
                    env=proof.session_env(),
                    cwd=proof.bare_origin.clone,
                    capture_output=True,
                    text=True,
                    timeout=RUN_TIMEOUT_SECONDS,
                    check=False,
                )
                result = proof.run(
                    proof.default_settings(), arguments, env=proof.session_env(), cwd=proof.bare_origin.clone
                )
            finally:
                subprocess.run(
                    ["security", "delete-keychain", str(keychain)], env=env, timeout=RUN_TIMEOUT_SECONDS, check=False
                )

            found = parse_probe(outside.stdout)
            assert found.get("PASSWORDS") == ["1"], (
                f"outside the sandbox the keychain entry is found: {stored.stderr}{outside.stdout}{outside.stderr}"
            )
            assert int(found["KEYCHAIN_BYTES"][0]) > 0
            hidden = parse_probe(result.stdout)
            assert hidden.get("PASSWORDS") == ["0"], result.stdout + result.stderr
            assert hidden.get("KEYCHAIN_BYTES") == ["0"], "the sandbox let the command read the keychain file"
            assert TOKEN not in result.stdout + result.stderr
