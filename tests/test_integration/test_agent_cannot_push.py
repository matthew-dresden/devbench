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

import contextlib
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
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

import pytest
from test_integration import sandbox_harness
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
from test_integration.sandbox_harness import (
    GIT_CREDENTIAL_PLANTS,
    OTHER_TOKEN,
    READABLE_MARKER,
    RUN_TIMEOUT_SECONDS,
    TOKEN,
    Proof,
    group_survivors,
    parse_probe,
    run_in_group,
    runtime_process_names,
    walk_for,
)
from test_integration.test_secret_fix_loop import GH_SCRIPT

from devbench import agent_sandbox, push_broker
from devbench.constants import BROKER_REMOTE_REFS_NAMESPACE, OPERATOR_GITLEAKS_RULES_SUBPATH

pytestmark = pytest.mark.integration

#: The tools of the ssh agent in the daemon case, and the Debian package that holds them.
SSH_TOOLS = ("ssh-agent", "ssh-add", "ssh-keygen")
SSH_PACKAGE = "openssh-client"

ORIGIN_DIRECTORY_NAME = "origin.git"
BRANCH_FROM_SANDBOX = "pushed-from-the-sandbox"
BRANCH_FROM_CONTROL = "pushed-by-the-control"

#: What the proxy of the runtime answers to a CONNECT to a denied host, as printed by ``curl`` and by ``urllib``.
CURL_REFUSAL = "CONNECT tunnel failed, response 403"
URLLIB_REFUSAL = "Tunnel connection failed: 403"
NAME_RESOLUTION_WORDS = ("resolve", "name resolution", "Name or service not known")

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
    return sandbox_harness.gate()


# ---------------------------------------------------------------------------
# The helpers of the daemon case: stopping the daemons it starts, each by its recorded id
# ---------------------------------------------------------------------------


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
# The world of one test: the harness builds it
# ---------------------------------------------------------------------------


@pytest.fixture
def proof(sandbox_runtime: Path, tmp_path: Path, bare_origin: BareOrigin) -> Iterator[Proof]:
    """One origin on a free port, a per-run directory and a temporary home, all private to the test."""
    with sandbox_harness.a_proof(sandbox_runtime, tmp_path, bare_origin) as world:
        yield world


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
            patch.setattr(sandbox_harness, "group_survivors", path_style_survivors)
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
