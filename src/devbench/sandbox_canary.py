"""The sandbox canary: the prerequisites of the agent sandbox on Linux, and the proof that it hides your sockets.

On Linux an agent command gets empty private views of the temp directories and of ``/run/user/<uid>``, so a socket of
yours there (an ssh agent, an editor, a password manager) is not visible to it. ``devbench start`` calls
:func:`prove_hidden` at every start: a small program runs under the pinned sandbox runtime and tries to connect to
sockets the parent made before it started and while it waited, to an abstract-namespace socket, to a loopback port
directly and through the proxy of the runtime, and to the socket ``SSH_AUTH_SOCK`` names. A start is refused only when
one of them connects or the proof could not run. Nothing turns the proof off.

Standard library only, and nothing of devbench but the constants. A test passes a function as the spawner, so no test
starts a process.
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import re
import selectors
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple, Protocol

from devbench import constants

_CONTROLS = ("control-socket", "write-per-run-tmp", "own-loopback")


class Runtime(NamedTuple):
    """The launcher of the sandbox runtime as found on ``PATH``, and the version its package file names."""

    command: Path
    version: str


class RuntimeMissingError(Exception):
    """No launcher of the runtime is on ``PATH``."""


class RuntimeWrongVersionError(Exception):
    """The launcher on ``PATH`` belongs to a runtime of another version than the pinned one."""

    def __init__(self, command: Path, found: str) -> None:
        super().__init__(f"{command} is version {found}")
        self.command, self.found = command, found


class RuntimeUnreadableError(Exception):
    """The version of the launcher on ``PATH`` could not be read from its package file."""

    def __init__(self, command: Path, reason: str) -> None:
        super().__init__(f"{command}: {reason}")
        self.command, self.reason = command, reason


class CanaryCouldNotRunError(Exception):
    """The proof could not be carried out, so it shows nothing and a start must be refused."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _reason(error: OSError) -> str:
    return error.strerror or str(error)


def _cannot(template: str, **fields: object) -> CanaryCouldNotRunError:
    return CanaryCouldNotRunError(template.format(**fields))


# ---------------------------------------------------------------------------
# The runtime and the prerequisites
# ---------------------------------------------------------------------------


def locate_runtime(path: str | None, expected_version: str) -> Runtime:
    """Find ``srt`` on *path* and check that its package is *expected_version*, exactly.

    The version is the ``version`` of the first ``package.json`` above the launcher (links followed, the way an npm
    global install lays it out) whose ``name`` is the runtime package; the launcher is never run, because outside npm
    ``srt --version`` prints another number. Any other string, a pre-release included, is the wrong version.

    Raises:
        RuntimeMissingError: No launcher on *path*, or the first one is found through a relative entry of it.
        RuntimeUnreadableError: The package file is missing, invalid, of no name or without a version.
        RuntimeWrongVersionError: The package is another version.
    """
    found = shutil.which(constants.SANDBOX_RUNTIME_COMMAND, path=path)
    if found is None or not Path(found).is_absolute():
        raise RuntimeMissingError(constants.SANDBOX_RUNTIME_COMMAND)
    command = Path(found)
    version = _package_version(command)
    if version != expected_version:
        raise RuntimeWrongVersionError(command, version)
    return Runtime(command, version)


def _package_version(command: Path) -> str:
    for directory in command.resolve().parents:
        candidate = directory / "package.json"
        try:
            content = json.loads(candidate.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            content = None
        if not isinstance(content, dict):
            reason = constants.SANDBOX_RUNTIME_BAD_PACKAGE_REASON_TEMPLATE.format(path=candidate)
            raise RuntimeUnreadableError(command, reason)
        if content.get("name") != constants.SANDBOX_RUNTIME_PACKAGE_NAME:
            continue
        if not isinstance(version := content.get("version"), str):
            reason = constants.SANDBOX_RUNTIME_NO_VERSION_REASON_TEMPLATE.format(path=candidate)
            raise RuntimeUnreadableError(command, reason)
        return version
    reason = constants.SANDBOX_RUNTIME_NO_PACKAGE_REASON_TEMPLATE.format(name=constants.SANDBOX_RUNTIME_PACKAGE_NAME)
    raise RuntimeUnreadableError(command, reason)


def _run_node(command: str) -> str:
    return subprocess.run(
        [command, constants.SANDBOX_NODE_VERSION_FLAG],
        capture_output=True,
        text=True,
        timeout=constants.AGENT_SANDBOX_PROBE_TIMEOUT_SECONDS,
        check=True,
    ).stdout


def _node_error(path: str | None, run_node: Callable[[str], str]) -> str | None:
    minimum = ".".join(str(part) for part in constants.SANDBOX_RUNTIME_NODE_MIN).removesuffix(".0")
    fields = {"minimum": minimum, "doc": constants.AGENT_SANDBOX_LINUX_DOC}
    node = shutil.which(constants.SANDBOX_NODE_COMMAND, path=path)
    if node is None:
        return constants.SANDBOX_NODE_MISSING_TEMPLATE.format(**fields)
    try:
        printed = run_node(node)
    except subprocess.CalledProcessError as error:
        reason = constants.SANDBOX_NODE_EXIT_REASON_TEMPLATE.format(code=error.returncode)
    except subprocess.TimeoutExpired:
        reason = constants.SANDBOX_NODE_TIMEOUT_REASON_TEMPLATE.format(
            seconds=constants.AGENT_SANDBOX_PROBE_TIMEOUT_SECONDS
        )
    except OSError as error:
        reason = _reason(error)
    else:
        match = re.match(constants.SANDBOX_NODE_VERSION_PATTERN, printed.strip())
        if match is None:
            reason = constants.SANDBOX_NODE_NO_VERSION_REASON
        elif tuple(int(part) for part in match.groups()) >= constants.SANDBOX_RUNTIME_NODE_MIN:
            return None
        else:
            return constants.SANDBOX_NODE_OLD_TEMPLATE.format(found=match.group(0), **fields)
    return constants.SANDBOX_NODE_UNREADABLE_TEMPLATE.format(reason=reason, **fields)


def _runtime_error(path: str | None) -> str | None:
    fields = {
        "version": constants.SANDBOX_RUNTIME_VERSION,
        "command": constants.SANDBOX_RUNTIME_INSTALL_COMMAND,
        "doc": constants.AGENT_SANDBOX_LINUX_DOC,
    }
    try:
        locate_runtime(path, constants.SANDBOX_RUNTIME_VERSION)
    except RuntimeMissingError:
        return constants.SANDBOX_RUNTIME_MISSING_TEMPLATE.format(**fields)
    except RuntimeWrongVersionError as error:
        return constants.SANDBOX_RUNTIME_WRONG_VERSION_TEMPLATE.format(path=error.command, found=error.found, **fields)
    except RuntimeUnreadableError as error:
        return constants.SANDBOX_RUNTIME_UNREADABLE_TEMPLATE.format(path=error.command, reason=error.reason, **fields)
    return None


def prerequisite_errors(system: str, path: str | None, run_node: Callable[[str], str] | None = None) -> list[str]:
    """Return one message for each tool of the agent sandbox that Linux lacks, Node.js first.

    Args:
        system: ``platform.system()``. Only Linux needs the tools, so any other system gives no message.
        path: The ``PATH`` to look in; the environment is never read.
        run_node: Runs ``node --version`` for the given executable and returns its output. A test passes a function
            so that nothing is started; the default runs the program, bounded by the timeout of the sandbox probe.

    Returns:
        The messages ``check`` and ``start`` print: an empty list when both tools are there and right.
    """
    if system != constants.SANDBOX_PREREQUISITE_SYSTEM:
        return []
    messages = [_node_error(path, run_node or _run_node), _runtime_error(path)]
    return [message for message in messages if message is not None]


def runtime_settings(policy: Mapping[str, Any], allowed_domains: Sequence[str]) -> dict[str, Any]:
    """Turn the policy ``start`` gives the SDK into the settings file the runtime launcher reads.

    The three file lists and the network section (the socket rule too) are copied, with the allowed domains replaced
    by *allowed_domains*. Nothing else of the policy is carried over.
    """
    sandbox = policy["sandbox"]
    return {
        "filesystem": {key: list(sandbox["filesystem"][key]) for key in ("denyRead", "allowWrite", "denyWrite")},
        "network": {**copy.deepcopy(dict(sandbox["network"])), "allowedDomains": list(allowed_domains)},
        "mandatoryDenySearchDepth": constants.SANDBOX_MANDATORY_DENY_SEARCH_DEPTH,
    }


def refusal_message(targets: Sequence[str]) -> str:
    """The text of a refusal because a canary connected to *targets*."""
    separated = constants.SANDBOX_CANARY_LIST_SEPARATOR.join(targets)
    return constants.SANDBOX_CANARY_REACHABLE_TEMPLATE.format(targets=separated, doc=constants.SANDBOX_CANARY_DOC)


def could_not_run_message(reason: str) -> str:
    """The text of a refusal because the canary could not run for *reason*."""
    return constants.SANDBOX_CANARY_COULD_NOT_RUN_TEMPLATE.format(reason=reason, doc=constants.SANDBOX_CANARY_DOC)


# ---------------------------------------------------------------------------
# The child process
# ---------------------------------------------------------------------------


class Child(Protocol):
    """What the proof needs of the program it started: lines in and out, an exit code and a way to end it."""

    def read_line(self, timeout: float) -> str | None: ...

    def write_line(self, text: str) -> None: ...

    def finish(self, timeout: float) -> int | None: ...

    def stderr_first_line(self) -> str: ...

    def stop(self) -> None: ...


def _readable(stream: Any, timeout: float) -> bool:
    with selectors.DefaultSelector() as selector:
        selector.register(stream.fileno(), selectors.EVENT_READ)
        return bool(selector.select(max(timeout, 0)))


class ProcessChild:
    """A started process, read through a selector so that a silent child can never block the parent."""

    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        self._process = process
        self._buffer = b""

    def read_line(self, timeout: float) -> str | None:
        """Return the next line of output within *timeout* seconds, or ``None`` at the end of output or the bound."""
        stdout = self._process.stdout
        assert stdout is not None
        deadline = time.monotonic() + timeout
        while b"\n" not in self._buffer:
            if not _readable(stdout, deadline - time.monotonic()):
                return None
            if not (chunk := os.read(stdout.fileno(), io.DEFAULT_BUFFER_SIZE)):
                break
            self._buffer += chunk
        if not self._buffer:
            return None
        line, _, self._buffer = self._buffer.partition(b"\n")
        return line.decode("utf-8", errors="replace")

    def write_line(self, text: str) -> None:
        stdin = self._process.stdin
        assert stdin is not None
        stdin.write(text.encode() + b"\n")
        stdin.flush()

    def finish(self, timeout: float) -> int | None:
        """Wait up to *timeout* seconds for the exit code; ``None`` when the process is still running."""
        try:
            return self._process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    def stderr_first_line(self) -> str:
        """The first non-empty line the process has written to its error output so far, cut short."""
        stderr = self._process.stderr
        assert stderr is not None
        if not _readable(stderr, 0):
            return ""
        text = os.read(stderr.fileno(), io.DEFAULT_BUFFER_SIZE).decode("utf-8", errors="replace")
        return next(
            (line.strip()[: constants.SANDBOX_CANARY_STDERR_MAX_CHARS] for line in text.splitlines() if line.strip()),
            "",
        )

    def stop(self) -> None:
        """End the process group that this canary started, then close the pipes. Never signals another group."""
        process = self._process
        if process.poll() is None:
            self._signal(signal.SIGTERM)
            try:
                process.wait(timeout=constants.SANDBOX_CANARY_STOP_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                self._signal(signal.SIGKILL)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=constants.SANDBOX_CANARY_STOP_GRACE_SECONDS)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()

    def _signal(self, number: signal.Signals) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self._process.pid, number)


def spawn_process(argv: Sequence[str], env: Mapping[str, str], cwd: Path) -> ProcessChild:
    """Start *argv* in a session of its own (so its whole group can be ended) with exactly the environment *env*."""
    return ProcessChild(
        subprocess.Popen(
            list(argv),
            env=dict(env),
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    )


# ---------------------------------------------------------------------------
# The proof
# ---------------------------------------------------------------------------


def _because(reason: str, child: Child) -> CanaryCouldNotRunError:
    detail = child.stderr_first_line()
    return CanaryCouldNotRunError(
        constants.SANDBOX_CANARY_DETAIL_TEMPLATE.format(reason=reason, detail=detail) if detail else reason
    )


def _remaining(deadline: float) -> float:
    if (left := deadline - time.monotonic()) <= 0:
        raise _cannot(constants.SANDBOX_CANARY_TIMEOUT_TEMPLATE, seconds=constants.SANDBOX_CANARY_TIMEOUT_SECONDS)
    return left


def _make_directory(stack: contextlib.ExitStack, directory: Path) -> None:
    try:
        directory.mkdir(mode=constants.SANDBOX_CANARY_DIR_MODE)
    except OSError as error:
        raise _cannot(constants.SANDBOX_CANARY_MAKE_FAILED_TEMPLATE, path=directory, reason=_reason(error)) from error
    stack.callback(shutil.rmtree, directory, ignore_errors=True)


def _unlink(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink()


def _listen(stack: contextlib.ExitStack, address: str | tuple[str, int]) -> socket.socket:
    """Listen on a path (or an abstract name, which starts with a NUL) or a loopback address and port, non-blocking.

    The parent then connects to the listener from outside and takes that connection off the queue, so a connection that
    is waiting later is the child's. Closing and removing happen when *stack* unwinds, whatever the way out.
    """
    listener = socket.socket(socket.AF_INET if isinstance(address, tuple) else socket.AF_UNIX, socket.SOCK_STREAM)
    stack.callback(listener.close)
    where = str(address).replace("\0", "@")
    try:
        listener.bind(address)
    except OSError as error:
        raise _cannot(constants.SANDBOX_CANARY_LISTEN_FAILED_TEMPLATE, path=where, reason=_reason(error)) from error
    if isinstance(address, str) and not address.startswith("\0"):
        stack.callback(_unlink, Path(address))
    listener.listen()
    listener.setblocking(False)
    timeout = constants.SANDBOX_CANARY_CONNECT_TIMEOUT_SECONDS
    try:
        with socket.socket(listener.family, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(listener.getsockname())
            if not _readable(listener, timeout):
                raise TimeoutError
            listener.accept()[0].close()
    except OSError as error:
        reason = error.strerror or type(error).__name__
        raise _cannot(constants.SANDBOX_CANARY_OWN_CONNECT_FAILED_TEMPLATE, where=where, reason=reason) from error
    return listener


def _has_pending(listener: socket.socket) -> bool:
    try:
        listener.accept()[0].close()
    except BlockingIOError:
        return False
    return True


def _ssh_agent_socket(environ: Mapping[str, str]) -> str:
    value = environ.get(constants.SANDBOX_SSH_AUTH_SOCK_ENV_VAR, "")
    try:
        return value if value and stat.S_ISSOCK(Path(value).stat().st_mode) else ""
    except OSError:
        return ""


def _read_report(child: Child, phase: int, keys: set[str], deadline: float) -> dict[str, Any]:
    if (line := child.read_line(_remaining(deadline))) is None:
        raise _because(constants.SANDBOX_CANARY_NO_LINE_REASON, child)
    try:
        report = json.loads(line)
    except ValueError:
        report = None
    targets = report.get("targets") if isinstance(report, dict) else None
    if (
        not isinstance(report, dict)
        or report.get("phase") != phase
        or not isinstance(targets, dict)
        or set(targets) != keys
        or not all(isinstance(value, bool) for value in targets.values())
        or (phase == 1 and not isinstance(report.get("controls"), dict))
    ):
        raise _because(constants.SANDBOX_CANARY_NOT_UNDERSTOOD_REASON, child)
    return report


def prove_hidden(
    *,
    runtime: Runtime | None,
    policy: Mapping[str, Any],
    run_root: Path,
    run_id: str,
    roots: Sequence[Path],
    environ: Mapping[str, str],
    spawn: Callable[[Sequence[str], Mapping[str, str], Path], Child] = spawn_process,
) -> list[str]:
    """Show, from inside the sandbox of *policy*, which of the canary's targets an agent command could reach.

    The parent (this process) listens on a socket made before the child starts and one made while it waits, in a
    directory of its own in each of *roots* (the directories the sandbox hides and git's credential cache directories),
    on an abstract-namespace name, on two loopback ports and in the per-run ``tmp`` directory (the control). The child
    connects to each; the parent also looks at the queue of every listener afterwards, so a connection counts even when
    the child does not report it. Everything made is removed on every way out, ``KeyboardInterrupt`` included.

    Args:
        runtime: The located launcher. ``None`` is a defect: the prerequisite check should have stopped devbench.
        policy: The policy ``start`` gives the SDK; the child runs under its lists.
        run_root: The per-run directory, whose ``tmp`` is the child's temp directory and working directory.
        run_id: The id of the run, which names the canary's directories and the abstract socket.
        roots: The directories to make a canary directory in.
        environ: The environment of ``start``: ``PATH`` and ``HOME`` reach the child, ``SSH_AUTH_SOCK`` names a target.
        spawn: Starts the child. A test passes a function that makes a scripted child.

    Returns:
        The targets that were reached, in words, in the order of the design's table; empty when none was.

    Raises:
        RuntimeError: *runtime* is ``None``.
        CanaryCouldNotRunError: The proof could not be carried out, which shows nothing.
    """
    if runtime is None:
        raise RuntimeError(constants.SANDBOX_CANARY_NO_RUNTIME_MESSAGE)
    tmp = run_root / constants.AGENT_TMP_DIR_NAME
    if not tmp.is_dir():
        raise _cannot(constants.SANDBOX_CANARY_NO_TMP_TEMPLATE, path=tmp)
    deadline = time.monotonic() + constants.SANDBOX_CANARY_TIMEOUT_SECONDS
    names = list(constants.AGENT_SANDBOX_LOOPBACK_DENIED_DOMAINS)
    host = constants.SANDBOX_CANARY_LOOPBACK_ADDRESS
    with contextlib.ExitStack() as stack:
        directories = {root: root / f"{constants.SANDBOX_CANARY_DIR_PREFIX}{run_id}" for root in roots}
        for directory in directories.values():
            _make_directory(stack, directory)
        paths = {
            "before": {
                root: directory / constants.SANDBOX_CANARY_BEFORE_SOCKET_NAME for root, directory in directories.items()
            },
            "after": {
                root: directory / constants.SANDBOX_CANARY_AFTER_SOCKET_NAME for root, directory in directories.items()
            },
        }
        before = {root: _listen(stack, str(path)) for root, path in paths["before"].items()}
        abstract = f"{constants.SANDBOX_CANARY_DIR_PREFIX}{run_id}"
        abstract_listener = _listen(stack, "\0" + abstract)
        loopback, proxy = _listen(stack, (host, 0)), _listen(stack, (host, 0))
        control_path = tmp / constants.SANDBOX_CANARY_CONTROL_SOCKET_NAME
        write_check = tmp / constants.SANDBOX_CANARY_WRITE_CHECK_NAME
        control = _listen(stack, str(control_path))
        stack.callback(_unlink, write_check)
        ssh = _ssh_agent_socket(environ)
        spec = {
            "connect_timeout": constants.SANDBOX_CANARY_CONNECT_TIMEOUT_SECONDS,
            "host": host,
            "before": {f"before:{root}": str(path) for root, path in paths["before"].items()},
            "after": {f"after:{root}": str(path) for root, path in paths["after"].items()},
            "abstract": abstract,
            "port": loopback.getsockname()[1],
            "proxy_port": proxy.getsockname()[1],
            "proxy_names": names,
            "control": str(control_path),
            "write_check": str(write_check),
            "ssh": ssh,
        }
        try:
            settings_dir = Path(tempfile.mkdtemp(prefix=constants.SANDBOX_CANARY_SETTINGS_DIR_PREFIX, dir=run_root))
        except OSError as error:
            raise _cannot(
                constants.SANDBOX_CANARY_MAKE_FAILED_TEMPLATE, path=run_root, reason=_reason(error)
            ) from error
        stack.callback(shutil.rmtree, settings_dir, ignore_errors=True)
        settings = settings_dir / constants.SANDBOX_CANARY_SETTINGS_FILE_NAME
        settings.write_text(json.dumps(runtime_settings(policy, names)), encoding="utf-8")
        argv = [
            str(runtime.command),
            constants.SANDBOX_RUNTIME_SETTINGS_FLAG,
            str(settings),
            constants.SANDBOX_RUNTIME_COMMAND_SEPARATOR,
            sys.executable,
            *constants.SANDBOX_CANARY_PYTHON_FLAGS,
            constants.SANDBOX_CANARY_CHILD_SOURCE,
            json.dumps(spec),
        ]
        env = {name: environ[name] for name in constants.SANDBOX_CANARY_ENV_NAMES if name in environ}
        env[constants.AGENT_TMPDIR_ENV_VAR] = env[constants.AGENT_CLAUDE_TMPDIR_ENV_VAR] = str(tmp)
        try:
            child = spawn(argv, env, tmp)
        except OSError as error:
            raise _cannot(
                constants.SANDBOX_CANARY_START_FAILED_TEMPLATE, command=runtime.command, reason=_reason(error)
            ) from error
        stack.callback(child.stop)

        keys = {
            *spec["before"],
            "abstract",
            "loopback",
            *(f"proxy:{name}" for name in names),
            *(["ssh-agent"] if ssh else []),
        }
        first = _read_report(child, 1, keys, deadline)
        for name in _CONTROLS:
            if first["controls"].get(name) is not True:
                raise _cannot(constants.SANDBOX_CANARY_CONTROL_FAILED_TEMPLATE, name=name)
        if not _has_pending(control):
            raise _cannot(constants.SANDBOX_CANARY_CONTROL_UNSEEN_TEMPLATE, path=control_path)
        after = {root: _listen(stack, str(path)) for root, path in paths["after"].items()}
        try:
            child.write_line("go")
        except OSError as error:
            raise _because(constants.SANDBOX_CANARY_TOLD_TO_GO_REASON, child) from error
        second = _read_report(child, 2, set(spec["after"]), deadline)
        if (code := child.finish(_remaining(deadline))) is None:
            raise _because(constants.SANDBOX_CANARY_HANG_REASON, child)
        if code != 0:
            raise _because(constants.SANDBOX_CANARY_EXIT_TEMPLATE.format(code=code), child)

        said = {**first["targets"], **second["targets"]}
        findings = [
            (constants.SANDBOX_CANARY_BEFORE_TEMPLATE.format(root=root), said[f"before:{root}"], before[root])
            for root in roots
        ]
        findings += [
            (constants.SANDBOX_CANARY_AFTER_TEMPLATE.format(root=root), said[f"after:{root}"], after[root])
            for root in roots
        ]
        findings += [
            (constants.SANDBOX_CANARY_ABSTRACT_WORDS, said["abstract"], abstract_listener),
            (constants.SANDBOX_CANARY_LOOPBACK_WORDS, said["loopback"], loopback),
            (constants.SANDBOX_CANARY_PROXY_WORDS, any(said[f"proxy:{name}"] for name in names), proxy),
        ]
        reached = [words for words, reported, listener in findings if _has_pending(listener) or reported]
        if ssh and said["ssh-agent"]:
            reached.append(constants.SANDBOX_CANARY_SSH_AGENT_TEMPLATE.format(path=ssh))
        return reached
