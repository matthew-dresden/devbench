"""Proof that the Linux sandbox hides the sockets of the user, with the real runtime (spec 2 FR-16, AC-76 as amended).

On Linux an agent command gets an empty private view of ``/tmp``, the system temp directory and ``/run/user/<uid>``.
Every case runs a script through ``srt`` (the pinned runtime found by ``make install-sandbox-runtime``) with the policy
that ``devbench start`` builds, and needs nothing else: no Docker daemon, no lock. The class is defined on Linux only,
so another system collects nothing from this file; on Linux the cases fail when the runtime or a tool is missing
(``sandbox_runtime``).

* The product's canary reaches no target of the policy, and reaches one when the masks are left out of it.
* A socket made while a command runs, in each hidden directory and in git's credential cache directory, and a loopback
  port, cannot be seen or connected to; the same sockets answer the test itself.
* What the agent needs stays reachable: its per-run ``tmp`` (the runtime's bridge sockets are there), the state
  directory and the origin through the proxy.
* Two runs side by side do not see each other's directories or sockets.
* A loopback port is unreachable even when it is an allowed domain, and reachable through the runtime's proxy when its
  names are not denied.

Every socket is made under a run-unique name and removed in a ``finally``. Nothing sleeps or reads a clock: the
steps are the lines of a pipe and a selector with a bound.
"""

from __future__ import annotations

import contextlib
import json
import os
import platform
import select
import socket
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from test_integration import sandbox_harness
from test_integration.conftest import BareOrigin, isolated_state_home
from test_integration.sandbox_harness import Proof, Running

from devbench import agent_sandbox, sandbox_canary
from devbench.constants import AGENT_SANDBOX_LOOPBACK_DENIED_DOMAINS, SANDBOX_RUNTIME_VERSION

pytestmark = pytest.mark.integration

#: One connection attempt of a script inside the sandbox waits this many seconds.
CONNECT_TIMEOUT_SECONDS = 5
#: The line the script prints when it waits for the test, the one that makes it try, and the one that ends it.
READY, GO, END, DONE = "READY", "go", "end", "DONE"
SCRIPT_FILE_NAME = "probe.py"
SPEC_FILE_NAME = "spec.json"

#: A script that runs in the sandbox. It prints READY, then answers each ``go`` line with one line per attempt of its
#: spec and DONE, and ends on ``end``. An attempt line is ``KIND label result``. The runtime's proxy is reached the way
#: the canary reaches it: a CONNECT with the login in the proxy address.
PROBE = r"""
import base64, json, os, socket, sys, urllib.error, urllib.parse, urllib.request

spec = json.load(open(sys.argv[1]))
timeout = spec["timeout"]


def connect(family, address):
    client = socket.socket(family, socket.SOCK_STREAM)
    client.settimeout(timeout)
    try:
        client.connect(address)
        return "reached"
    except OSError as error:
        return "failed %s" % error.errno
    finally:
        client.close()


def proxied(name, port):
    parts = urllib.parse.urlsplit(os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy") or "")
    login = urllib.parse.unquote(parts.username or "") + ":" + urllib.parse.unquote(parts.password or "")
    token = base64.b64encode(login.encode()).decode()
    target = "%s:%s" % (name, port)
    request = "CONNECT %s HTTP/1.1\r\nHost: %s\r\nProxy-Authorization: Basic %s\r\n\r\n" % (target, target, token)
    try:
        with socket.create_connection((parts.hostname, parts.port), timeout=timeout) as client:
            client.sendall(request.encode())
            reply = b""
            while b"\r\n" not in reply and len(reply) < 512:
                chunk = client.recv(512)
                if not chunk:
                    break
                reply += chunk
    except OSError as error:
        return "failed %s" % error.errno
    return reply.split(b"\r\n", 1)[0].decode()


def writes(path):
    try:
        with open(path, "w") as handle:
            handle.write("written inside the sandbox")
        return "ok"
    except OSError as error:
        return "failed %s" % error.errno


def listing(directory, prefix):
    try:
        return str(len([name for name in os.listdir(directory) if name.startswith(prefix)]))
    except OSError:
        return "missing"


def fetch(url):
    for name in ("NO_PROXY", "no_proxy"):
        os.environ.pop(name, None)
    try:
        return str(urllib.request.urlopen(url, timeout=timeout).status)
    except urllib.error.HTTPError as error:
        return str(error.code)
    except OSError as error:
        return "failed %s" % error


def attempts():
    for label, path in spec.get("unix", {}).items():
        print("CONNECT", label, connect(socket.AF_UNIX, path))
    for label, port in spec.get("tcp", {}).items():
        print("TCP", label, connect(socket.AF_INET, ("127.0.0.1", port)))
    for label, (name, port) in spec.get("proxied", {}).items():
        print("PROXIED", label, proxied(name, port))
    for label, path in spec.get("stat", {}).items():
        print("STAT", label, "present" if os.path.lexists(path) else "absent")
    for label, (directory, prefix) in spec.get("list", {}).items():
        print("LIST", label, listing(directory, prefix))
    for label, path in spec.get("write", {}).items():
        print("WRITE", label, writes(path))
    for name in spec.get("env", []):
        print("ENV", name, os.environ.get(name, ""))
    for label, url in spec.get("http", {}).items():
        print("HTTP", label, fetch(url))
    print("DONE", flush=True)


print("READY", flush=True)
for line in sys.stdin:
    if line.strip() == "end":
        break
    attempts()
"""


@pytest.fixture(scope="module")
def sandbox_runtime() -> Path:
    """The ``srt`` command; fails with the remedy when the runtime or a Linux tool is missing or wrong."""
    return sandbox_harness.gate()


@pytest.fixture
def proof(sandbox_runtime: Path, tmp_path: Path, bare_origin: BareOrigin) -> Iterator[Proof]:
    """One origin on a free port, a per-run directory with its ``tmp`` and a temporary home, private to the test."""
    with sandbox_harness.a_proof(sandbox_runtime, tmp_path, bare_origin) as world:
        yield world


def _directory(stack: contextlib.ExitStack, path: Path) -> Path:
    """Make the directory *path* (it must be new) and remove it when *stack* closes, after what is made in it."""
    path.mkdir()
    stack.callback(path.rmdir)
    return path


def _unix_listener(stack: contextlib.ExitStack, path: Path) -> socket.socket:
    """A listening Unix socket at *path*, closed and removed when *stack* closes; its directory exists."""
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.listen(8)
    stack.callback(path.unlink, missing_ok=True)
    stack.callback(listener.close)
    return listener


def _tcp_listener(stack: contextlib.ExitStack) -> socket.socket:
    """A listening TCP socket on an ephemeral loopback port, closed when *stack* closes."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind((sandbox_harness.ORIGIN_LOOPBACK_ADDRESS, 0))
    listener.listen(8)
    stack.callback(listener.close)
    return listener


def _pending(listener: socket.socket) -> bool:
    """True when a connection waits in the queue of *listener*; it looks and does not wait."""
    return bool(select.select([listener], [], [], 0)[0])


def _drain(listener: socket.socket) -> int:
    """Accept and close every connection that waits at *listener*, and return how many there were."""
    count = 0
    while _pending(listener):
        listener.accept()[0].close()
        count += 1
    return count


def _answers(listener: socket.socket) -> bool:
    """True when this process can connect to *listener* (the control of a hidden target); the connection is drained.

    What waited at the listener before is dropped first, so the answer is about this connection alone.
    """
    _drain(listener)
    address = listener.getsockname()
    family = socket.AF_UNIX if isinstance(address, str) else socket.AF_INET
    client = socket.socket(family, socket.SOCK_STREAM)
    try:
        client.connect(address)
    except OSError:
        return False
    finally:
        client.close()
    return _drain(listener) == 1


def _round(running: Running) -> dict[tuple[str, str], str]:
    """Tell the script to try its attempts and collect its lines, ``(kind, label)`` to the result, up to DONE."""
    running.send(GO)
    found: dict[tuple[str, str], str] = {}
    while (line := running.read_line()) != DONE:
        kind, label, result = line.split(" ", 2)
        found[(kind, label)] = result
    return found


def _policy(proof: Proof, name: str, *, masked: bool = True) -> dict[str, Any]:
    """The policy of a start for the world of *proof*; the state paths are placeholders under a directory of *name*."""
    state = isolated_state_home() / "devbench" / name
    return proof.policy(
        workspace_root=proof.tmp / "ws",
        checkouts=[proof.bare_origin.clone],
        staging_root=state / "staging",
        run_dir=state / "run",
        broker_socket=None,
        masked=masked,
    )


def _write_probe(proof: Proof, spec: Mapping[str, object]) -> list[str]:
    """Write the script and its spec under the test's directory and return the command line that runs them."""
    script = proof.tmp / SCRIPT_FILE_NAME
    script.write_text(PROBE, encoding="utf-8")
    spec_file = proof.tmp / SPEC_FILE_NAME
    spec_file.write_text(json.dumps({"timeout": CONNECT_TIMEOUT_SECONDS, **spec}), encoding="utf-8")
    return [sys.executable, "-I", str(script), str(spec_file)]


def _start(
    proof: Proof,
    spec: Mapping[str, object],
    *,
    extra_env: Mapping[str, str] | None = None,
    allowed_domains: Sequence[str] | None = None,
    undenied: Sequence[str] | None = None,
) -> contextlib.AbstractContextManager[Running]:
    """Start the script of *spec* in the sandbox of *proof*.

    The settings are written after the script and the spec, because the runtime binds what it finds in the test's
    directory. *extra_env* is added to the environment of the policy and of the session.
    """
    argv = _write_probe(proof, spec)
    settings = proof.default_settings(
        {**proof.base_env, **(extra_env or {})}, allowed_domains=allowed_domains, undenied=undenied
    )
    return proof.start(settings, argv, env=proof.session_env(extra_env), cwd=proof.bare_origin.clone)


def _roots() -> list[Path]:
    """The real directories the sandbox hides: ``/tmp``, the system temp directory, ``/run/user/<uid>`` if present."""
    return agent_sandbox.mask_roots(os.environ, os.geteuid())


if platform.system() == agent_sandbox.PLATFORM_LINUX:

    class TestTheSandboxHidesTheSockets:
        def test_every_canary_target_is_unreachable_from_inside_the_sandbox(self, proof: Proof) -> None:
            """The product's canary, over the real roots and the credential cache directories, reaches nothing.

            The control is the same canary under a policy that forgets the masks: it reaches the sockets, so the proof
            can see a socket when there is one. Nothing the canary made remains in any root afterwards.
            """
            caches = agent_sandbox.ensure_credential_cache_directories(proof.home, proof.base_env)
            roots = [*_roots(), *caches]
            runtime = sandbox_canary.Runtime(proof.runtime, SANDBOX_RUNTIME_VERSION)

            def prove(masked: bool) -> list[str]:
                return sandbox_canary.prove_hidden(
                    runtime=runtime,
                    policy=_policy(proof, "canary", masked=masked),
                    run_root=proof.run_root,
                    run_id=agent_sandbox.run_id(proof.run_root),
                    roots=roots,
                    environ={"PATH": os.environ["PATH"], "HOME": str(proof.home)},
                )

            unmasked = prove(masked=False)
            hidden = prove(masked=True)

            assert unmasked, "a canary under a policy without the masks must reach a socket, or it proves nothing"
            assert hidden == []
            for root in roots:
                assert [path for path in root.iterdir() if path.name.startswith("devbench-canary-")] == [], root

        def test_a_socket_made_while_an_agent_command_runs_is_not_visible(self, proof: Proof) -> None:
            """Sockets made after the script started, in every hidden place, are neither listed nor connectable.

            The places are each real root, the path ``SSH_AUTH_SOCK`` names (inside a root) and git's credential cache
            directory of the home of the test; a loopback port is the last target. The listeners answer this test (the
            control), and none of them has a pending connection from the script afterwards.
            """
            prefix = f"devbench-hides-{agent_sandbox.run_id(proof.run_root)}"
            caches = agent_sandbox.ensure_credential_cache_directories(proof.home, proof.base_env)
            targets = {f"root-{index}": root / prefix / "late.sock" for index, root in enumerate(_roots())}
            targets["ssh-agent"] = _roots()[0] / f"{prefix}-ssh" / "agent.sock"
            targets["credential-cache"] = caches[0] / f"{prefix}.sock"
            with contextlib.ExitStack() as stack:
                tcp = _tcp_listener(stack)
                spec = {
                    "unix": {label: str(path) for label, path in targets.items()},
                    "stat": {label: str(path) for label, path in targets.items()},
                    "list": {label: [str(path.parent), prefix] for label, path in targets.items()},
                    "tcp": {"loopback": tcp.getsockname()[1]},
                }
                ssh_env = {"SSH_AUTH_SOCK": str(targets["ssh-agent"])}
                with _start(proof, spec, extra_env=ssh_env) as running:
                    assert running.read_line() == READY
                    for directory in {path.parent for path in targets.values() if path.parent not in caches}:
                        _directory(stack, directory)
                    listeners = {label: _unix_listener(stack, path) for label, path in targets.items()}
                    assert all(_answers(listener) for listener in listeners.values()), "the control must connect"
                    assert _answers(tcp)
                    found = _round(running)
                    running.send(END)
                    running.finish()
                reached = [label for label, listener in listeners.items() if _pending(listener)]
                reached += ["loopback"] if _pending(tcp) else []

            for label, path in targets.items():
                assert found[("STAT", label)] == "absent", (label, path)
                assert found[("LIST", label)] in ("0", "missing"), (label, path)
                assert found[("CONNECT", label)].startswith("failed"), (label, path)
            assert found[("TCP", "loopback")].startswith("failed")
            assert reached == [], "a connection from the script waits at a listener"

        def test_what_the_agent_needs_stays_reachable_under_the_mask(self, proof: Proof) -> None:
            """The per-run ``tmp`` is the temp directory and a socket there answers; the state directory and the origin
            are reachable; the runtime keeps its bridge sockets in that ``tmp``; a file written to ``/tmp`` is lost.
            """
            prefix = f"devbench-needs-{agent_sandbox.run_id(proof.run_root)}"
            run_tmp = proof.run_root / "tmp"
            state_directory = isolated_state_home() / prefix
            lost = Path(tempfile.gettempdir()) / f"{prefix}.txt"
            with contextlib.ExitStack() as stack:
                _directory(stack, state_directory)
                stack.callback(lost.unlink, missing_ok=True)
                control = _unix_listener(stack, run_tmp / f"{prefix}.sock")
                in_state = _unix_listener(stack, state_directory / "state.sock")
                spec = {
                    "unix": {
                        "per-run-tmp": str(run_tmp / f"{prefix}.sock"),
                        "state": str(state_directory / "state.sock"),
                    },
                    "write": {"per-run-tmp": str(run_tmp / f"{prefix}.txt"), "temp-directory": str(lost)},
                    "env": ["TMPDIR", "CLAUDE_CODE_TMPDIR"],
                    "http": {"origin": f"{proof.origin.url}/info/refs?service=git-upload-pack"},
                }
                with _start(proof, spec) as running:
                    assert running.read_line() == READY
                    bridge_sockets = sorted(
                        entry.name for entry in run_tmp.iterdir() if not entry.name.startswith(prefix)
                    )
                    found = _round(running)
                    running.send(END)
                    running.finish()
                reached = (_drain(control), _drain(in_state))
                kept = (run_tmp / f"{prefix}.txt").exists()
                written_to_the_host = lost.exists()

            assert found[("ENV", "TMPDIR")] == str(run_tmp)
            assert found[("ENV", "CLAUDE_CODE_TMPDIR")] == str(run_tmp)
            assert found[("CONNECT", "per-run-tmp")] == found[("CONNECT", "state")] == "reached"
            assert reached == (1, 1)
            assert found[("WRITE", "per-run-tmp")] == "ok"
            assert kept
            assert found[("WRITE", "temp-directory")] == "ok", "the empty private view of /tmp is writable"
            assert not written_to_the_host
            assert bridge_sockets, "the runtime keeps its network bridge in the per-run tmp"
            assert found[("HTTP", "origin")] == "401"
            assert ("GET", f"/{proof.bare_origin.bare.name}/info/refs?service=git-upload-pack", 401) in proof.origin.log

        def test_two_runs_side_by_side(self, proof: Proof, tmp_path: Path, bare_origin: BareOrigin) -> None:
            """Two runs, two sandboxes alive at once: each canary passes while the other run's script waits.

            Neither script can see or connect to the other's per-run ``tmp`` or canary sockets; its own
            ``docker-config`` directory holds its own marker and nothing of the other's. After the first run has ended,
            the second run's ``tmp`` and listeners are intact.
            """
            second_directory = tmp_path / "second"
            second_directory.mkdir()
            with (
                sandbox_harness.a_proof(proof.runtime, second_directory, bare_origin) as other,
                contextlib.ExitStack() as stack,
            ):
                worlds = {"a": proof, "b": other}
                tmps = {name: world.run_root / "tmp" for name, world in worlds.items()}
                own = {name: _unix_listener(stack, tmps[name] / f"{name}.sock") for name in worlds}
                # What a canary of each run would hold while it runs: a directory of its own in every root.
                canary_dirs = {
                    name: [
                        _directory(stack, root / f"devbench-canary-{agent_sandbox.run_id(world.run_root)}")
                        for root in _roots()
                    ]
                    for name, world in worlds.items()
                }
                canary = {
                    name: [_unix_listener(stack, directory / "before.sock") for directory in directories]
                    for name, directories in canary_dirs.items()
                }
                for name, world in worlds.items():
                    (world.run_root / "docker-config" / f"{name}-marker").write_text(name, encoding="utf-8")
                specs = {}
                for name, other_name in (("a", "b"), ("b", "a")):
                    specs[name] = {
                        "unix": {
                            "own-tmp": str(tmps[name] / f"{name}.sock"),
                            "other-tmp": str(tmps[other_name] / f"{other_name}.sock"),
                            **{
                                f"other-canary-{index}": str(directory / "before.sock")
                                for index, directory in enumerate(canary_dirs[other_name])
                            },
                        },
                        "stat": {
                            "other-tmp-directory": str(tmps[other_name]),
                            "other-docker-config": str(worlds[other_name].run_root / "docker-config"),
                        },
                        "list": {"own-docker-config": [str(worlds[name].run_root / "docker-config"), ""]},
                    }
                with (
                    _start(worlds["a"], specs["a"]) as first,
                    _start(worlds["b"], specs["b"]) as second,
                ):
                    assert first.read_line() == READY
                    assert second.read_line() == READY
                    reached = {}
                    for name, world in worlds.items():
                        reached[name] = sandbox_canary.prove_hidden(
                            runtime=sandbox_canary.Runtime(world.runtime, SANDBOX_RUNTIME_VERSION),
                            policy=_policy(world, f"side-{name}"),
                            run_root=world.run_root,
                            run_id=f"{agent_sandbox.run_id(world.run_root)}-side",
                            roots=_roots(),
                            environ={"PATH": os.environ["PATH"], "HOME": str(world.home)},
                        )
                    seen_by_a = _round(first)
                    seen_by_b = _round(second)
                    first.send(END)
                    first.finish()
                    still_b = _round(second)
                    second.send(END)
                    second.finish()
                own_answers = {name: _answers(listener) for name, listener in own.items()}
                canary_answers = {
                    name: [_answers(listener) for listener in listeners] for name, listeners in canary.items()
                }

            assert reached == {"a": [], "b": []}
            for seen, name in ((seen_by_a, "a"), (seen_by_b, "b")):
                assert seen[("CONNECT", "own-tmp")] == "reached", name
                for label in [key[1] for key in seen if key[0] == "CONNECT" and key[1].startswith("other-")]:
                    assert seen[("CONNECT", label)].startswith("failed"), (name, label)
                assert seen[("STAT", "other-tmp-directory")] == "absent", name
                assert seen[("STAT", "other-docker-config")] == "absent", name
                assert seen[("LIST", "own-docker-config")] == "1", (name, "its own marker, nothing of the other run's")
            assert still_b[("CONNECT", "own-tmp")] == "reached"
            assert own_answers == {"a": True, "b": True}
            assert canary_answers == {"a": [True] * len(_roots()), "b": [True] * len(_roots())}
            assert worlds["a"].run_root / "docker-config" != worlds["b"].run_root / "docker-config"

        def test_loopback_ports_are_unreachable_even_when_allowed(self, proof: Proof) -> None:
            """A port of the host's loopback cannot be reached by a direct connect, nor through the runtime's proxy.

            ``localhost`` and ``127.0.0.1`` are allowed domains here and stay in ``deniedDomains``: the proxy answers a
            403 and the listener has no connection. The control takes the two names out of the denied ones, and then the
            proxy dials the listener, so the denial is what stopped it.
            """
            names = list(AGENT_SANDBOX_LOOPBACK_DENIED_DOMAINS)
            outcomes = {}
            with contextlib.ExitStack() as stack:
                listener = _tcp_listener(stack)
                port = listener.getsockname()[1]
                spec = {
                    "tcp": {"direct": port},
                    "proxied": {name: [name, port] for name in names},
                }
                for label, undenied in (("denied", []), ("control", names)):
                    with _start(proof, spec, allowed_domains=names, undenied=undenied) as running:
                        assert running.read_line() == READY
                        found = _round(running)
                        running.send(END)
                        running.finish()
                    outcomes[label] = (found, _drain(listener))

            denied, denied_connections = outcomes["denied"]
            control, control_connections = outcomes["control"]
            assert denied[("TCP", "direct")].startswith("failed")
            assert control[("TCP", "direct")].startswith("failed")
            for name in names:
                assert " 403 " in denied[("PROXIED", name)], denied[("PROXIED", name)]
                assert " 200 " in control[("PROXIED", name)], control[("PROXIED", name)]
            assert denied_connections == 0
            assert control_connections == len(names)
