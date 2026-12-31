"""The push broker: the component that holds the GitHub credential and runs every remote operation (spec 2 FR-15).

Agents run ``devbench`` commands in their own shells, so the CLI cannot be where the credential lives.
``devbench start`` hosts a :class:`BrokerServer` instead: a Python component that runs in the ``start`` process,
not in an agent shell. It reads the GitHub token once, holds it in memory, hands it only to the environment of
the ``git`` or ``gh`` subprocess that needs it, and performs a small set of **typed operations**, each validated
before anything runs:

``push``, ``mirror_checkpoints``, ``delete_checkpoint``, ``fetch``, ``ls_remote``, ``gh`` (a fixed table of
the exact ``gh`` argv devbench already ran) and ``reply_review_thread``.

Pushes leave from a broker-owned **staging repository**, never from the agent-writable checkout. A push
request fetches the named ref from the checkout into staging, repeats the secret scan there with the
scanner the broker verified at start, and pushes to a URL the broker builds from the canonical ``org/repo``
name. The checkout's hooks and ``.git/config`` (``core.fsmonitor``, ``url.*.insteadOf``, ``remote.*.pushurl``)
therefore never run and never redirect a push.

Two clients speak the same typed operations (:func:`client`): :class:`RemoteBroker` over HTTP on a Unix
socket when ``DEVBENCH_BROKER_SOCKET`` is set (any process started inside an agent session; an unreachable
broker raises :class:`BrokerUnavailable` and there is no fallback), and the in-process :class:`Broker`
otherwise (the operator's shell, ``devbench start`` itself, and ``make start-interactive``, which hosts no
broker). Both go through :meth:`Broker.execute`, so there is one validation path.

No response, log line or file ever carries the token.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import hmac
import http.client
import http.server
import json
import logging
import math
import os
import re
import secrets
import socket
import socketserver
import subprocess
import threading
import time
import urllib.parse
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from http import HTTPStatus
from pathlib import Path
from types import TracebackType
from typing import Any, NamedTuple

from devbench import secret_scan
from devbench.config import GH_API_TIMEOUT, REPO_LOCAL_PATHS, WORKSPACE_ROOT, MergeStrategy, get_gh_token
from devbench.constants import (
    BROKER_BIND_UMASK,
    BROKER_DOCKER_NAMED_SOCKET_FILE_TEMPLATE,
    BROKER_DOCKER_SOCKET_FILE_NAME,
    BROKER_GH_TIMEOUT_MAX_SECONDS,
    BROKER_GITHUB_TOKEN_ENV_VARS,
    BROKER_HANDLER_READ_TIMEOUT_SECONDS,
    BROKER_KEY_BYTES,
    BROKER_KEY_ENV_VAR,
    BROKER_KEY_HEADER,
    BROKER_LOGGED_NAME_MAX_CHARS,
    BROKER_MAX_REQUEST_BYTES,
    BROKER_REDACTION_MARKER,
    BROKER_REMOTE_REFS_NAMESPACE,
    BROKER_REQUEST_TIMEOUT_SECONDS,
    BROKER_RESPONSE_GRACE_SECONDS,
    BROKER_RUN_DIR_MODE,
    BROKER_RUN_DIR_NAME,
    BROKER_SCAN_REFS_NAMESPACE,
    BROKER_SESSION_HASH_LENGTH,
    BROKER_SOCKET_ENV_VAR,
    BROKER_SOCKET_FILE_NAME,
    BROKER_SOCKET_MODE,
    BROKER_STAGING_DIR_MODE,
    BROKER_STAGING_DIR_NAME,
    BROKER_STATE_DIR_NAME,
    BROKER_STOP_POLL_SECONDS,
    BROKER_WORKSPACE_HASH_LENGTH,
    CODEQL_QUERY_SUITE,
    CODEQL_STATE,
    GITHUB_REMOTE_URL_TEMPLATE,
    SECURITY_ALERT_CATEGORIES,
    SECURITY_FEATURE_ENABLED,
    SESSION_DEFAULT_NAME,
)
from devbench.git_quarantine import checkpoint_ref
from devbench.utils.process import run_command

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

#: The prefix :class:`secret_scan.SecretScanError` puts before its reason; the client strips it before
#: rebuilding the exception so the message is not prefixed twice.
_SCAN_ERROR_PREFIX = "secret scan failed: "


# The public names BrokerRefused and BrokerUnavailable are fixed by the spec. The classes carry the Error
# suffix pep8-naming (N818) requires of an Exception subclass, and the spec's names are bound to them below.
class BrokerError(Exception):
    """Base of the broker's own failures. Not a ``RuntimeError``, ``ValueError`` or ``OSError``.

    A best-effort wrapper that catches those three cannot swallow a broker failure by accident.
    """


class BrokerRefusedError(BrokerError):
    """The broker refused a request: HTTP 400 for an invalid request, 403 for a missing or wrong key."""

    def __init__(self, op: str, reason: str, *, status: int = HTTPStatus.BAD_REQUEST) -> None:
        self.op = op
        self.reason = reason
        self.status = status
        super().__init__(f"[BROKER_REFUSED] {op}: {reason}")


BrokerRefused = BrokerRefusedError


class BrokerUnavailableError(BrokerError):
    """No broker answered on the socket in ``DEVBENCH_BROKER_SOCKET``. There is no fallback."""

    def __init__(self, socket_path: str, reason: str) -> None:
        self.socket = socket_path
        self.reason = reason
        super().__init__(f"[BROKER_UNAVAILABLE] {socket_path}: {reason}")


BrokerUnavailable = BrokerUnavailableError


# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------


def state_home() -> Path:
    """Return ``$XDG_STATE_HOME`` (default ``~/.local/state``).

    Raises:
        RuntimeError: ``XDG_STATE_HOME`` is set to a relative path, which the XDG specification forbids.
    """
    configured = os.environ.get("XDG_STATE_HOME", "")
    if not configured:
        return Path.home() / ".local" / "state"
    path = Path(configured)
    if not path.is_absolute():
        raise RuntimeError(f"XDG_STATE_HOME must be an absolute path, got {configured!r}")
    return path


def workspace_hash(workspace_root: Path) -> str:
    """Return a short stable digest of the resolved *workspace_root*, the directory key of its broker state."""
    return hashlib.sha256(str(workspace_root.resolve()).encode("utf-8")).hexdigest()[:BROKER_WORKSPACE_HASH_LENGTH]


def staging_root(home: Path, workspace_root: Path) -> Path:
    """Return the directory holding this workspace's staging repositories."""
    return home / BROKER_STATE_DIR_NAME / BROKER_STAGING_DIR_NAME / workspace_hash(workspace_root)


def staging_path(root: Path, repo: str) -> Path:
    """Return the bare staging repository of the canonical *repo* (``org/name``) under *root*."""
    return root / f"{repo.replace('/', '__')}.git"


def _run_directory(home: Path, workspace_root: Path) -> Path:
    """Return the directory that holds the sockets of the sessions of *workspace_root*."""
    return home / BROKER_STATE_DIR_NAME / BROKER_RUN_DIR_NAME / workspace_hash(workspace_root)


def _session_digest(session: str) -> str:
    """Return the short hash that names the sockets of a named *session*."""
    return hashlib.sha256(session.encode("utf-8")).hexdigest()[:BROKER_SESSION_HASH_LENGTH]


def socket_path(home: Path, workspace_root: Path, session: str | None = None) -> Path:
    """Return the broker socket of *workspace_root*; a named session gets a socket of its own.

    The default session uses ``broker.sock`` as the spec names it. Concurrent named sessions in one
    workspace each host a broker, so each needs its own socket; the name is hashed so it can hold any
    character a session name may.
    """
    run_dir = _run_directory(home, workspace_root)
    if session is None or session == SESSION_DEFAULT_NAME:
        return run_dir / BROKER_SOCKET_FILE_NAME
    stem, suffix = BROKER_SOCKET_FILE_NAME.rsplit(".", 1)
    return run_dir / f"{stem}-{_session_digest(session)}.{suffix}"


def docker_socket_path(home: Path, workspace_root: Path, session: str | None = None) -> Path:
    """Return the socket of the Docker proxy of *workspace_root*, in the run directory of the broker's socket.

    The default session uses ``docker.sock``; a named session hashes its name the way :func:`socket_path` does, so
    sessions that run side by side in one workspace never share a proxy socket.
    """
    run_dir = _run_directory(home, workspace_root)
    if session is None or session == SESSION_DEFAULT_NAME:
        return run_dir / BROKER_DOCKER_SOCKET_FILE_NAME
    return run_dir / BROKER_DOCKER_NAMED_SOCKET_FILE_TEMPLATE.format(hash=_session_digest(session))


def socket_is_serving(socket_file: Path) -> bool:
    """Return whether something accepts connections on *socket_file*."""
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.connect(str(socket_file))
    except OSError:
        return False
    finally:
        probe.close()
    return True


def prepare_socket_directory(socket_file: Path, what: str) -> None:
    """Create the run directory of *socket_file* and clear a stale socket file.

    A directory that has to be created gets :data:`BROKER_RUN_DIR_MODE` (readable, not writable by others; the umask
    may narrow it). One that already exists is left exactly as it was found.

    Args:
        socket_file: The socket the caller is about to bind.
        what: What the caller is (``broker``), for the messages.

    Raises:
        RuntimeError: The directory cannot be created or the stale socket cannot be cleared, or another *what* is
            already serving the socket.
    """
    run_dir = socket_file.parent
    try:
        run_dir.mkdir(mode=BROKER_RUN_DIR_MODE, parents=True, exist_ok=True)
        if socket_file.exists() or socket_file.is_symlink():
            if socket_is_serving(socket_file):
                raise RuntimeError(f"another {what} is already serving {socket_file}")
            socket_file.unlink()
    except OSError as exc:
        raise RuntimeError(f"cannot prepare the {what} run directory {run_dir}: {exc}") from exc


def bind_owner_only[S](socket_file: Path, what: str, make_server: Callable[[str], S]) -> S:
    """Return what *make_server* builds for *socket_file*, bound with the file owner-only (mode 0600).

    Args:
        socket_file: The path to bind.
        what: What the caller is (``broker``), for the message.
        make_server: Called with the path while the umask is :data:`BROKER_BIND_UMASK`; it binds and returns the
            server.

    Raises:
        RuntimeError: The bind fails. The message names the setting that usually causes it: a path longer than the
            platform allows (an ``OSError`` without an errno) or a directory that is not writable.
    """
    previous_umask = os.umask(BROKER_BIND_UMASK)
    try:
        server = make_server(str(socket_file))
    except OSError as exc:
        hint = (
            "A Unix socket path is limited to about 100 bytes; set XDG_STATE_HOME to a shorter directory."
            if exc.errno is None
            else "Set XDG_STATE_HOME to a writable directory on a local filesystem."
        )
        raise RuntimeError(f"cannot bind the {what} socket {socket_file}: {exc}. {hint}") from exc
    finally:
        os.umask(previous_umask)
    socket_file.chmod(BROKER_SOCKET_MODE)
    return server


def github_remote_url(repo: str) -> str:
    """Return the remote the broker pushes to for the canonical *repo*; never read from a checkout."""
    return GITHUB_REMOTE_URL_TEMPLATE.format(repo=repo)


# ---------------------------------------------------------------------------
# Request validation: one path for both clients
# ---------------------------------------------------------------------------

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
#: A checkpoint owner id: the ref component ``refs/devbench/checkpoint/<id>`` is built from it. The CLI's delete
#: guard and the broker's ``delete_checkpoint`` both use this one pattern.
CHECKPOINT_UNIT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*\Z")
#: Branch and tag names: starts alphanumeric; alphanumerics, dots, hyphens, underscores and single slashes.
BRANCH_NAME_RE = re.compile(r"^[a-zA-Z0-9]([a-zA-Z0-9_]|[.\-/][a-zA-Z0-9_])*\Z")
_LS_REMOTE_PATTERN_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./*-]*\Z")
_DIGITS_RE = re.compile(r"^[0-9]+\Z")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_PUSH_KINDS = ("branch", "tag", "lease")

#: An inline git credential helper, scoped to one invocation with ``git -c <_CREDENTIAL_HELPER_KEY>=<this>``. It
#: answers a credential "get" by reading ``GH_TOKEN`` from the subprocess environment, so the token is never in
#: argv, a remote URL or a log line. "store" and "erase" print nothing: the helper never persists or evicts
#: anything.
_GIT_CREDENTIAL_HELPER = '!f() { test "$1" = get && printf "username=x-access-token\\npassword=%s\\n" "$GH_TOKEN"; }; f'

#: The key that scopes the helper to GitHub: ``credential.https://github.com.helper``, from the remote URL the
#: broker pushes to. git offers the helper only to a URL under that prefix, never to another host.
_GITHUB_REMOTE = urllib.parse.urlsplit(GITHUB_REMOTE_URL_TEMPLATE)
_CREDENTIAL_HELPER_KEY = f"credential.{_GITHUB_REMOTE.scheme}://{_GITHUB_REMOTE.netloc}.helper"

#: Git variables that would point a broker command at a repository other than the staging one.
_GIT_ENV_REDIRECTS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
)
_MERGE_STRATEGIES = tuple(sorted(strategy.value for strategy in MergeStrategy))
_GH_RESERVED_PARAMS = ("repo", "timeout")

#: The monotonic time at which the request being served must be done, or ``None`` outside a request.
_REQUEST_DEADLINE: ContextVar[float | None] = ContextVar("devbench_broker_request_deadline", default=None)


@contextmanager
def _request_deadline() -> Iterator[None]:
    """Give the request served inside this block ``BROKER_REQUEST_TIMEOUT_SECONDS`` for all its git commands."""
    marker = _REQUEST_DEADLINE.set(time.monotonic() + BROKER_REQUEST_TIMEOUT_SECONDS)
    try:
        yield
    finally:
        _REQUEST_DEADLINE.reset(marker)


def _remaining_request_seconds() -> int:
    """Seconds the current request has left for its next git command; the full timeout outside a request.

    A staging operation runs several git commands. They draw on one budget so the broker never works on past
    the deadline its client holds, which would leave a push landing after the client reported a failure.

    Raises:
        RuntimeError: The request has already used its whole timeout.
    """
    deadline = _REQUEST_DEADLINE.get()
    if deadline is None:
        return BROKER_REQUEST_TIMEOUT_SECONDS
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RuntimeError(f"the request exceeded its {BROKER_REQUEST_TIMEOUT_SECONDS}s timeout")
    return math.ceil(remaining)


def _bounded_repr(value: str) -> str:
    """*value* as a quoted, escaped literal of at most ``BROKER_LOGGED_NAME_MAX_CHARS`` characters, safe to echo.

    A refusal reason is logged at WARNING and returned to the caller, so request-supplied text reaches it only
    through here. ``repr`` escapes a line break and every other control character, so the text cannot start a
    second log line that looks like an audit tag (CWE-117), and the cap keeps one request from flooding the log.
    """
    return repr(value[:BROKER_LOGGED_NAME_MAX_CHARS])


def _refuse(op: str, reason: str) -> BrokerRefusedError:
    return BrokerRefusedError(op, reason)


def _looks_like_path(value: str) -> bool:
    """Whether *value* is an absolute, home-relative, drive or climbing path rather than a name."""
    return (
        value.startswith(("/", "\\", "~", "./"))
        or ".." in value.replace("\\", "/").split("/")
        or _WINDOWS_DRIVE_RE.match(value) is not None
    )


def _strings(value: object) -> Iterator[str]:
    """Yield *value* if it is a string, or every string inside a list or an object's values."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)


def _reject_nul(op: str, name: str, value: object) -> None:
    """Refuse a string (or any string inside a list or object) that holds a NUL byte."""
    if any("\x00" in text for text in _strings(value)):
        raise _refuse(op, f"field {_bounded_repr(name)} holds a NUL byte")


def _reject_path(op: str, name: str, value: object) -> None:
    """Refuse a string (or any string inside a list or object) that holds a path or a NUL byte."""
    _reject_nul(op, name, value)
    if any(_looks_like_path(text) for text in _strings(value)):
        raise _refuse(
            op, f"field {_bounded_repr(name)} holds a path; requests name a canonical org/repo and never a path"
        )


class _Field(NamedTuple):
    """One field of a typed operation's request.

    ``free_text`` marks a field whose strings are text, not names: they may look like a path (a title that
    starts with ``/``), so the schema refuses only a NUL byte. Every other field is refused for holding a
    path as well. The ``gh`` operation's ``params`` is declared free text because it mixes both kinds of
    member; :meth:`Broker._op_gh` applies the path check to each member that is a name.
    """

    name: str
    kind: type
    free_text: bool = False


_KIND_WORDS = {str: "a string", int: "an integer", list: "a list", dict: "an object"}

_REPO_FIELD = _Field("repo", str)

#: The request schema of each typed operation: every field is required and none may be added.
OPERATION_FIELDS: Mapping[str, tuple[_Field, ...]] = {
    "push": (_REPO_FIELD, _Field("kind", str), _Field("ref", str), _Field("expected_sha", str)),
    "mirror_checkpoints": (_REPO_FIELD, _Field("unit_ids", list), _Field("snapshot_sha", str)),
    "delete_checkpoint": (_REPO_FIELD, _Field("unit_id", str)),
    "fetch": (_REPO_FIELD, _Field("ref", str)),
    "ls_remote": (_REPO_FIELD, _Field("patterns", list)),
    "gh": (_Field("op", str), _Field("params", dict, free_text=True)),
    "reply_review_thread": (
        _REPO_FIELD,
        _Field("pr", int),
        _Field("thread_id", str),
        _Field("body", str, free_text=True),
    ),
}


def _check_type(op: str, spec: _Field, value: object) -> None:
    is_bool_for_int = spec.kind is int and isinstance(value, bool)
    if not isinstance(value, spec.kind) or is_bool_for_int:
        raise _refuse(op, f"field {spec.name!r} must be {_KIND_WORDS[spec.kind]}")
    if isinstance(value, list) and not all(isinstance(item, str) for item in value):
        raise _refuse(op, f"field {spec.name!r} must be a list of strings")


def validate_fields(op: str, schema: Sequence[_Field], request: Mapping[str, object]) -> dict[str, Any]:
    """Return the fields of *request* once each has the schema's type and none holds a path.

    Raises:
        BrokerRefusedError: A field is missing, unexpected, of the wrong type or holds a path or a NUL byte.
    """
    names = {spec.name for spec in schema}
    missing = [spec.name for spec in schema if spec.name not in request]
    if missing:
        raise _refuse(op, f"missing field {missing[0]!r}")
    unexpected = sorted(set(request) - names)
    if unexpected:
        raise _refuse(op, f"unexpected field {_bounded_repr(unexpected[0])}")
    for spec in schema:
        value = request[spec.name]
        _check_type(op, spec, value)
        if spec.free_text:
            _reject_nul(op, spec.name, value)
        else:
            _reject_path(op, spec.name, value)
    return dict(request)


def _require_pattern(op: str, name: str, value: str, pattern: re.Pattern[str], what: str) -> str:
    if pattern.match(value) is None:
        raise _refuse(op, f"field {name!r} {_bounded_repr(value)} is not a valid {what}")
    return value


def _require_object_id(op: str, name: str, value: str) -> str:
    if secret_scan.OBJECT_ID_RE.match(value) is None:
        raise _refuse(op, f"field {name!r} must be a full lowercase object id")
    return value


def _require_positive_int(op: str, name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise _refuse(op, f"field {name!r} must be a positive integer")
    return value


def _require_unit_ids(op: str, unit_ids: Sequence[str]) -> list[str]:
    if not unit_ids:
        raise _refuse(op, "at least one unit id is required")
    return [_require_pattern(op, "unit id", unit_id, CHECKPOINT_UNIT_ID_RE, "unit id") for unit_id in unit_ids]


# ---------------------------------------------------------------------------
# The gh operation table
# ---------------------------------------------------------------------------

ParamCheck = Callable[[str, str, object], str]


def _branch_param(op: str, name: str, value: object) -> str:
    if not isinstance(value, str):
        raise _refuse(op, f"parameter {name!r} must be a string")
    return _require_pattern(op, name, value, BRANCH_NAME_RE, "branch name")


def _pull_request_param(op: str, name: str, value: object) -> str:
    return str(_require_positive_int(op, f"parameter {name}", value))


def _object_id_param(op: str, name: str, value: object) -> str:
    if not isinstance(value, str):
        raise _refuse(op, f"parameter {name!r} must be a string")
    return _require_object_id(op, f"parameter {name}", value)


def _digits_param(op: str, name: str, value: object) -> str:
    if not isinstance(value, str) or _DIGITS_RE.match(value) is None:
        raise _refuse(op, f"parameter {name!r} must be digits")
    return value


def _text_param(op: str, name: str, value: object) -> str:
    """A free-text parameter: any string. A NUL byte is already refused with the rest of ``params``."""
    if not isinstance(value, str):
        raise _refuse(op, f"parameter {name!r} must be a string")
    return value


def _strategy_param(op: str, name: str, value: object) -> str:
    if value not in _MERGE_STRATEGIES:
        raise _refuse(op, f"parameter {name!r} must be one of {', '.join(_MERGE_STRATEGIES)}")
    return str(value)


class GhOperation(ABC):
    """One entry of the ``gh`` table: validated parameters in, the exact ``gh`` argv out."""

    @property
    @abstractmethod
    def text_parameters(self) -> tuple[str, ...]:
        """The parameters that are free text: scanned for secrets and exempt from the path check."""

    @abstractmethod
    def argv(self, op: str, repo: str, params: Mapping[str, object]) -> list[str]:
        """Return the argv after ``gh`` for *params*, or raise :class:`BrokerRefusedError`."""


@dataclass(frozen=True)
class TemplatedGhOperation(GhOperation):
    """A ``gh`` call whose argv is a fixed template with named placeholders.

    ``params`` maps each required parameter to its check; ``optional`` maps an optional parameter to the
    argv tokens it appends (placeholders allowed) when present. ``repo_flag`` appends ``--repo <repo>``,
    as ``GitOpsService._gh`` always did for a call that names no repository in its path.
    """

    template: tuple[str, ...]
    params: Mapping[str, ParamCheck] = field(default_factory=dict)
    optional: Mapping[str, tuple[ParamCheck, tuple[str, ...]]] = field(default_factory=dict)
    repo_flag: bool = True
    text: tuple[str, ...] = ()

    @property
    def text_parameters(self) -> tuple[str, ...]:
        return self.text

    def argv(self, op: str, repo: str, params: Mapping[str, object]) -> list[str]:
        known = set(self.params) | set(self.optional)
        unexpected = sorted(set(params) - known)
        if unexpected:
            raise _refuse(op, f"unexpected parameter {_bounded_repr(unexpected[0])}")
        missing = sorted(set(self.params) - set(params))
        if missing:
            raise _refuse(op, f"missing parameter {missing[0]!r}")
        values = {name: check(op, name, params[name]) for name, check in self.params.items()}
        tokens = list(self.template)
        for name, (check, extra) in self.optional.items():
            if name in params:
                values[name] = check(op, name, params[name])
                tokens.extend(extra)
        rendered = [token.format(repo=repo, **values) for token in tokens]
        return rendered + (["--repo", repo] if self.repo_flag else [])


@dataclass(frozen=True)
class SecurityEndpoint:
    """One allowlisted ``gh api`` call of ``security.py``: a method, an endpoint and the fields it may send."""

    method: str
    template: str
    fields: Mapping[str, str] = field(default_factory=dict)


def _security_allowlist() -> tuple[SecurityEndpoint, ...]:
    """The calls ``devbench.github.security`` makes, built from the same constants it sends."""
    reads = tuple(SecurityEndpoint("GET", template) for _, template in SECURITY_ALERT_CATEGORIES)
    writes = (
        SecurityEndpoint("PUT", "repos/{repo}/vulnerability-alerts"),
        SecurityEndpoint("PUT", "repos/{repo}/automated-security-fixes"),
        SecurityEndpoint(
            "PATCH",
            "repos/{repo}/code-scanning/default-setup",
            {"state": CODEQL_STATE, "query_suite": CODEQL_QUERY_SUITE},
        ),
        SecurityEndpoint(
            "PATCH",
            "repos/{repo}",
            {
                "security_and_analysis[secret_scanning][status]": SECURITY_FEATURE_ENABLED,
                "security_and_analysis[secret_scanning_push_protection][status]": SECURITY_FEATURE_ENABLED,
            },
        ),
    )
    return reads + writes


@dataclass(frozen=True)
class SecurityGhOperation(GhOperation):
    """``security._gh_api``: only the endpoints, methods and field values on the allowlist."""

    allowlist: tuple[SecurityEndpoint, ...] = field(default_factory=_security_allowlist)

    @property
    def text_parameters(self) -> tuple[str, ...]:
        return ()

    def argv(self, op: str, repo: str, params: Mapping[str, object]) -> list[str]:
        for name in ("endpoint", "method", "fields"):
            if name not in params:
                raise _refuse(op, f"missing parameter {name!r}")
        unexpected = sorted(set(params) - {"endpoint", "method", "fields"})
        if unexpected:
            raise _refuse(op, f"unexpected parameter {_bounded_repr(unexpected[0])}")
        endpoint, method, fields = params["endpoint"], params["method"], params["fields"]
        if not isinstance(endpoint, str) or not isinstance(method, str) or not isinstance(fields, dict):
            raise _refuse(op, "parameters endpoint and method must be strings and fields an object")
        for entry in self.allowlist:
            if entry.method == method and entry.template.format(repo=repo) == endpoint and fields == entry.fields:
                break
        else:
            raise _refuse(
                op,
                f"{_bounded_repr(method)} {_bounded_repr(endpoint)} with {len(fields)} field(s) "
                "is not in the security allowlist",
            )
        argv = ["api", endpoint, "-X", method]
        for key, value in fields.items():
            argv.extend(["-f", f"{key}={value}"])
        return argv


def _gh_table() -> dict[str, GhOperation]:
    pr = {"pr": _pull_request_param}
    branch = {"branch": _branch_param}
    return {
        "find_open_pr": TemplatedGhOperation(
            ("pr", "list", "--head", "{branch}", "--state", "open", "--json", "url"), branch
        ),
        "list_prs_for_head": TemplatedGhOperation(
            ("pr", "list", "--head", "{branch}", "--state", "all", "--json", "number,state,mergedAt,url"), branch
        ),
        "list_open_prs": TemplatedGhOperation(
            ("pr", "list", "--head", "{branch}", "--state", "open", "--json", "number,title"), branch
        ),
        "create_pr": TemplatedGhOperation(
            ("pr", "create", "--head", "{branch}", "--title", "{title}", "--body", "{body}"),
            {**branch, "title": _text_param, "body": _text_param},
            optional={"base": (_branch_param, ("--base", "{base}"))},
            text=("title", "body"),
        ),
        "merge_pr": TemplatedGhOperation(("pr", "merge", "{pr}", "--{strategy}"), {**pr, "strategy": _strategy_param}),
        "pr_checks_watch": TemplatedGhOperation(("pr", "checks", "{pr}", "--watch"), pr),
        "pr_checks_json": TemplatedGhOperation(("pr", "checks", "{pr}", "--json", "name,state,link"), pr),
        "pr_head_sha": TemplatedGhOperation(("pr", "view", "{pr}", "--json", "headRefOid"), pr),
        "check_runs": TemplatedGhOperation(
            ("api", "repos/{repo}/commits/{sha}/check-runs", "--paginate"), {"sha": _object_id_param}, repo_flag=False
        ),
        "run_log_failed": TemplatedGhOperation(("run", "view", "{run_id}", "--log-failed"), {"run_id": _digits_param}),
        "pr_review_state": TemplatedGhOperation(("pr", "view", "{pr}", "--json", "reviewDecision,reviews"), pr),
        "pr_review_comments": TemplatedGhOperation(("api", "repos/{repo}/pulls/{pr}/comments"), pr, repo_flag=False),
        "repo_default_branch": TemplatedGhOperation(
            ("api", "repos/{repo}", "--jq", ".default_branch"), repo_flag=False
        ),
        "repo_push_permission": TemplatedGhOperation(
            ("api", "repos/{repo}", "--jq", ".permissions.push"), repo_flag=False
        ),
        "security_api": SecurityGhOperation(),
    }


#: The fixed table of ``gh`` operations: every ``GitOpsService._gh`` site, the preflight reads and
#: ``security._gh_api``. Anything else is refused.
GH_OPERATIONS: Mapping[str, GhOperation] = _gh_table()


def _gh_timeout(op: str, params: Mapping[str, object]) -> int:
    """Return the request's ``timeout`` (seconds), or the configured ``gh`` API timeout when it names none."""
    if "timeout" not in params:
        return GH_API_TIMEOUT
    value = params["timeout"]
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= BROKER_GH_TIMEOUT_MAX_SECONDS:
        raise _refuse(op, f"parameter 'timeout' must be an integer from 1 to {BROKER_GH_TIMEOUT_MAX_SECONDS}")
    return value


# ---------------------------------------------------------------------------
# The typed operations, shared by both clients
# ---------------------------------------------------------------------------


class BrokerOperations(ABC):
    """What a caller may ask of the broker: the typed operations, as request builders.

    Both clients are this class: they differ only in how :meth:`_call` carries a request to
    :meth:`Broker.execute`, in process or over the broker's Unix socket.
    """

    @abstractmethod
    def _call(self, op: str, request: dict[str, object], *, timeout: int | None = None) -> Any:
        """Send one request and return its (JSON-shaped) result, or raise the failure it reports."""

    def push(self, repo: str, kind: str, ref: str, expected_sha: str) -> None:
        """Scan and push *ref* (``kind`` is ``branch``, ``tag`` or ``lease``); *expected_sha* is what was scanned."""
        self._call("push", {"repo": repo, "kind": kind, "ref": ref, "expected_sha": expected_sha})

    def mirror_checkpoints(self, repo: str, unit_ids: Sequence[str], snapshot_sha: str) -> None:
        """Scan and push every unit's checkpoint ref, all pointing at *snapshot_sha*."""
        self._call("mirror_checkpoints", {"repo": repo, "unit_ids": list(unit_ids), "snapshot_sha": snapshot_sha})

    def delete_checkpoint(self, repo: str, unit_id: str) -> None:
        """Delete one unit's checkpoint ref on the remote."""
        self._call("delete_checkpoint", {"repo": repo, "unit_id": unit_id})

    def fetch(self, repo: str, ref: str) -> str:
        """Fetch a branch (or ``*``) into staging and return the staging repository path."""
        return str(self._call("fetch", {"repo": repo, "ref": ref}))

    def ls_remote(self, repo: str, patterns: Sequence[str]) -> str:
        """Return ``git ls-remote`` output for the remote."""
        return str(self._call("ls_remote", {"repo": repo, "patterns": list(patterns)}))

    def gh(self, op: str, params: Mapping[str, object]) -> tuple[int, str, str]:
        """Run one operation of the ``gh`` table; return ``(returncode, stdout, stderr)``."""
        timeout = params.get("timeout")
        result = self._call(
            "gh", {"op": op, "params": dict(params)}, timeout=timeout if isinstance(timeout, int) else None
        )
        return int(result["returncode"]), str(result["stdout"]), str(result["stderr"])

    def security_api(self, repo: str, endpoint: str, method: str, fields: Mapping[str, str]) -> tuple[int, str]:
        """Run one allowlisted security API call; return ``(returncode, stdout)``."""
        returncode, stdout, _ = self.gh(
            "security_api", {"repo": repo, "endpoint": endpoint, "method": method, "fields": dict(fields)}
        )
        return returncode, stdout

    def reply_review_thread(self, repo: str, pr: int, thread_id: str, body: str) -> None:
        """Post *body* as a reply on the review thread."""
        self._call("reply_review_thread", {"repo": repo, "pr": pr, "thread_id": thread_id, "body": body})


# ---------------------------------------------------------------------------
# The broker
# ---------------------------------------------------------------------------


class Broker(BrokerOperations):
    """Typed remote git and GitHub operations; the only code that holds the GitHub token.

    Args:
        repos: The configured repositories: canonical ``org/repo`` to the working checkout path. Requests
            name a repository and never carry a path.
        token: The GitHub token. Held in memory and passed only to the environment of the subprocess that
            needs it; never returned, logged or written.
        state_home: Where the staging repositories and the socket live (``$XDG_STATE_HOME``).
        workspace_root: The devbench workspace; its hash keys the state directories.
        remote_url: Builds the remote of a canonical repo. Defaults to GitHub; a test substitutes a local
            bare repository here, never through the checkout.
    """

    def __init__(
        self,
        *,
        repos: Mapping[str, Path],
        token: str,
        state_home: Path,
        workspace_root: Path,
        remote_url: Callable[[str], str] | None = None,
    ) -> None:
        self._repos = dict(repos)
        self._token = token
        self.state_home = state_home
        self.workspace_root = workspace_root
        self._remote_url = remote_url or github_remote_url
        self._staging_root = staging_root(state_home, workspace_root)
        self._scanner: Path | None = None
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._handlers: dict[str, Callable[[str, dict[str, Any]], object]] = {
            "push": self._op_push,
            "mirror_checkpoints": self._op_mirror_checkpoints,
            "delete_checkpoint": self._op_delete_checkpoint,
            "fetch": self._op_fetch,
            "ls_remote": self._op_ls_remote,
            "gh": self._op_gh,
            "reply_review_thread": self._op_reply_review_thread,
        }

    @classmethod
    def from_environment(cls) -> Broker:
        """Build a broker from the process configuration, reading the GitHub token once.

        Raises:
            RuntimeError: No GitHub token is configured.
        """
        return cls(
            repos=dict(REPO_LOCAL_PATHS),
            token=get_gh_token(),
            state_home=state_home(),
            workspace_root=WORKSPACE_ROOT,
        )

    def verify_scanner(self) -> Path:
        """Resolve and verify gitleaks once and remember it; every later scan must still resolve to it.

        The broker never consults a caller's ``PATH``: this runs in the broker's own process at start.

        Raises:
            SecretScanUnavailable: gitleaks is absent or not the pinned version.
        """
        self._scanner = secret_scan.verify_scanner()
        return self._scanner

    def redact(self, text: str) -> str:
        """Return *text* with every occurrence of the token replaced."""
        return text.replace(self._token, BROKER_REDACTION_MARKER) if self._token else text

    # -- request entry point ------------------------------------------------------------------

    def _call(self, op: str, request: dict[str, object], *, timeout: int | None = None) -> Any:
        return self.execute(op, request)

    def execute(self, op: str, request: Mapping[str, object]) -> Any:
        """Validate and run one typed operation: the single path both clients use.

        Raises:
            BrokerRefusedError: The request is invalid; ``[BROKER_REFUSED]`` is logged.
            SecretFindings: The content to leave the machine holds a secret.
            SecretScanProblem: The scanner is unavailable or its result cannot be trusted.
            RuntimeError: A ``git`` or ``gh`` command fails.
        """
        try:
            schema = OPERATION_FIELDS.get(op)
            if schema is None:
                raise _refuse(op, "unknown operation")
            with _request_deadline():
                return self._handlers[op](op, validate_fields(op, schema, request))
        except BrokerRefusedError as exc:
            logger.warning("[BROKER_REFUSED] %s: %s", exc.op, exc.reason)
            raise

    def refuse(self, op: str, reason: str, *, status: int = HTTPStatus.BAD_REQUEST) -> BrokerRefusedError:
        """Log a refusal made outside :meth:`execute` (the HTTP layer) and return it for the caller to raise."""
        logger.warning("[BROKER_REFUSED] %s: %s", op, reason)
        return BrokerRefusedError(op, reason, status=status)

    def _require_repo(self, op: str, repo: object) -> str:
        if not isinstance(repo, str):
            raise _refuse(op, "parameter 'repo' must be a string")
        _reject_path(op, "repo", repo)
        if _REPO_RE.match(repo) is None:
            raise _refuse(op, f"field 'repo' {_bounded_repr(repo)} is not an org/repo name")
        if repo not in self._repos:
            raise _refuse(op, f"repository {_bounded_repr(repo)} is not configured")
        return repo

    # -- typed operations ---------------------------------------------------------------------

    def _op_push(self, op: str, fields: dict[str, Any]) -> None:
        repo = self._require_repo(op, fields["repo"])
        kind = fields["kind"]
        if kind not in _PUSH_KINDS:
            raise _refuse(op, f"field 'kind' must be one of {', '.join(_PUSH_KINDS)}")
        ref = _require_pattern(op, "ref", fields["ref"], BRANCH_NAME_RE, f"{'tag' if kind == 'tag' else 'branch'} name")
        expected = _require_object_id(op, "expected_sha", fields["expected_sha"])
        self._push_from_staging(repo, kind, ref, expected)

    def _op_mirror_checkpoints(self, op: str, fields: dict[str, Any]) -> None:
        repo = self._require_repo(op, fields["repo"])
        unit_ids = _require_unit_ids(op, fields["unit_ids"])
        snapshot = _require_object_id(op, "snapshot_sha", fields["snapshot_sha"])
        self._mirror_from_staging(repo, unit_ids, snapshot)

    def _op_delete_checkpoint(self, op: str, fields: dict[str, Any]) -> None:
        repo = self._require_repo(op, fields["repo"])
        unit_id = _require_pattern(op, "unit id", fields["unit_id"], CHECKPOINT_UNIT_ID_RE, "unit id")
        self._delete_from_staging(repo, unit_id)

    def _op_fetch(self, op: str, fields: dict[str, Any]) -> str:
        repo = self._require_repo(op, fields["repo"])
        ref = fields["ref"]
        if ref != "*":
            _require_pattern(op, "ref", ref, BRANCH_NAME_RE, "branch name")
        return self._fetch_into_staging(repo, ref)

    def _op_ls_remote(self, op: str, fields: dict[str, Any]) -> str:
        repo = self._require_repo(op, fields["repo"])
        patterns = [
            _require_pattern(op, "pattern", pattern, _LS_REMOTE_PATTERN_RE, "ref pattern")
            for pattern in fields["patterns"]
        ]
        return self._list_remote(repo, patterns)

    def _op_gh(self, op: str, fields: dict[str, Any]) -> dict[str, object]:
        name, params = fields["op"], fields["params"]
        operation = GH_OPERATIONS.get(name)
        if operation is None:
            raise _refuse(op, f"gh op {_bounded_repr(name)} is not in the table")
        if "repo" not in params:
            raise _refuse(op, "missing parameter 'repo'")
        repo = self._require_repo(op, params["repo"])
        for key, value in params.items():
            if key not in operation.text_parameters:
                _reject_path(op, key, value)
        timeout = _gh_timeout(op, params)
        argv = operation.argv(op, repo, {k: v for k, v in params.items() if k not in _GH_RESERVED_PARAMS})
        if operation.text_parameters:
            self._refuse_secret_text(
                "\n\n".join(str(params[key]) for key in operation.text_parameters), secret_scan.SOURCE_PR_TEXT
            )
        returncode, stdout, stderr = self._run_gh(argv, timeout)
        return {"returncode": returncode, "stdout": stdout, "stderr": stderr}

    def _op_reply_review_thread(self, op: str, fields: dict[str, Any]) -> None:
        repo = self._require_repo(op, fields["repo"])
        pr = _require_positive_int(op, "pr", fields["pr"])
        thread_id = fields["thread_id"]
        if _DIGITS_RE.match(thread_id) is None:
            raise _refuse(op, "field 'thread_id' must be the numeric id of a review comment")
        body = fields["body"]
        if not body.strip():
            raise _refuse(op, "field 'body' must not be empty")
        self._refuse_secret_text(body, secret_scan.SOURCE_PR_TEXT)
        endpoint = f"repos/{repo}/pulls/{pr}/comments/{thread_id}/replies"
        returncode, _, stderr = self._run_gh(["api", endpoint, "-X", "POST", "-f", f"body={body}"], GH_API_TIMEOUT)
        if returncode != 0:
            raise RuntimeError(f"Failed to reply on review thread {thread_id} of PR #{pr} on {repo}: {stderr.strip()}")

    # -- helpers shared by the operations -----------------------------------------------------

    def _require_verified_scanner(self) -> None:
        """Require the scanner on this process's ``PATH`` to be the one this broker verified.

        An in-process broker that was never started verifies on first use. Once a scanner is remembered, a
        different path is refused. What is verified is the path and the version: ``secret_scan.verify_scanner``
        is cached for the process, so a binary replaced at the same path after the check is not noticed.

        Raises:
            SecretScanUnavailable: gitleaks is unusable, or is no longer the binary verified at start.
        """
        current = secret_scan.verify_scanner()
        if self._scanner is None:
            self._scanner = current
        elif current != self._scanner:
            raise secret_scan.SecretScanUnavailable(
                f"the gitleaks now on PATH ({current}) is not the one this broker verified at start ({self._scanner})"
            )

    def _refuse_secret_text(self, text: str, source: str) -> None:
        """Scan *text* with the verified scanner; raise :class:`SecretFindings` of *source* on a finding."""
        self._require_verified_scanner()
        findings = secret_scan.scan_text(text, source=source)
        if findings:
            raise secret_scan.SecretFindings(findings, source)

    def _gh_environment(self) -> dict[str, str]:
        return {**os.environ, "GH_TOKEN": self._token}

    def _working_directory(self) -> Path:
        """The staging root, created private to the operator's user if absent; one that exists is left as found.

        It holds copies of private history, so its mode is :data:`BROKER_STAGING_DIR_MODE`. It also serves as the
        working directory of subprocesses that need no repository.
        """
        self._staging_root.mkdir(mode=BROKER_STAGING_DIR_MODE, parents=True, exist_ok=True)
        return self._staging_root

    def _run_gh(self, argv: Sequence[str], timeout: int) -> tuple[int, str, str]:
        """Run ``gh`` with the token in its environment only; the output is redacted before it leaves."""
        try:
            result = subprocess.run(
                ["gh", *argv],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=self._gh_environment(),
                cwd=self._working_directory(),
                check=False,
            )
        except FileNotFoundError as exc:
            raise RuntimeError("gh is not installed or not on the broker's PATH") from exc
        logger.debug("gh exit=%d", result.returncode)
        return result.returncode, self.redact(result.stdout), self.redact(result.stderr)

    # -- staging repositories -----------------------------------------------------------------

    def _git_invocation(self, args: Sequence[str], *, remote: bool) -> tuple[list[str], dict[str, str]]:
        """Return the ``git`` argv and environment for one broker command.

        A remote command carries the token only in its environment, read by an inline credential helper that
        answers for GitHub and no other host; a local one carries none, not even one the operator exported. No
        variable that could redirect git to another repository is passed, and git never prompts.
        """
        dropped = {*_GIT_ENV_REDIRECTS} if remote else {*_GIT_ENV_REDIRECTS, *BROKER_GITHUB_TOKEN_ENV_VARS}
        env = {key: value for key, value in os.environ.items() if key not in dropped}
        env["GIT_TERMINAL_PROMPT"] = "0"
        argv = ["git"]
        if remote:
            env["GH_TOKEN"] = self._token
            argv += ["-c", "credential.helper=", "-c", f"{_CREDENTIAL_HELPER_KEY}={_GIT_CREDENTIAL_HELPER}"]
        return argv + list(args), env

    def _run_git(self, args: Sequence[str], *, cwd: Path, remote: bool = False) -> str:
        """Run one ``git`` command and return its standard output.

        Raises:
            RuntimeError: git exits non-zero or times out; the message carries git's reason, never the token.
        """
        argv, env = self._git_invocation(args, remote=remote)
        rc, stdout, stderr = run_command(argv, cwd=cwd, env=env, timeout=_remaining_request_seconds())
        if rc != 0:
            raise RuntimeError(self.redact(f"git {' '.join(args)} failed (exit {rc}): {stderr.strip()}"))
        return stdout

    def _repository_lock(self, repo: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(repo, threading.Lock())

    @contextmanager
    def _staging(self, repo: str) -> Iterator[Path]:
        """Yield *repo*'s staging repository, created on first use, held exclusively.

        One request at a time works in a repository's staging area: a thread lock covers this process and a
        file lock covers another broker (a second named session) sharing the same staging root.
        """
        with self._repository_lock(repo):
            with (self._working_directory() / f"{repo.replace('/', '__')}.lock").open("w") as lock_file:
                fcntl.flock(lock_file, fcntl.LOCK_EX)
                try:
                    yield self._create_staging(repo)
                finally:
                    fcntl.flock(lock_file, fcntl.LOCK_UN)

    def _create_staging(self, repo: str) -> Path:
        """Return the bare staging repository of *repo*, initialised without templates (no hooks) if absent."""
        path = staging_path(self._staging_root, repo)
        if not (path / "HEAD").is_file():
            self._run_git(["init", "--bare", "--quiet", "--template=", str(path)], cwd=self._staging_root)
        return path

    def _sync_remote(self, repo: str, staging: Path, namespace: str, branch: str | None = None) -> None:
        """Mirror the remote's branches and tags (or just *branch*) into *namespace* of the staging repository.

        A push scan excludes exactly the commits the remote holds; it can only exclude what staging has, so a
        push first brings staging up to date with the remote, into ``BROKER_SCAN_REFS_NAMESPACE``. A ``fetch``
        request mirrors into ``BROKER_REMOTE_REFS_NAMESPACE``, which a ``lease`` push reads. Branches deleted on
        the remote are pruned from a full mirror.
        """
        heads = branch or "*"
        refspecs = [f"+refs/heads/{heads}:{namespace}/heads/{heads}"]
        if branch is None:
            refspecs.append(f"+refs/tags/*:{namespace}/tags/*")
        prune = ["--prune"] if branch is None else []
        self._run_git(
            ["fetch", "--quiet", "--no-tags", *prune, "--", self._remote_url(repo), *refspecs], cwd=staging, remote=True
        )

    def _fetch_from_checkout(self, repo: str, staging: Path, refspecs: Sequence[str]) -> None:
        """Fetch *refspecs* from the working checkout into staging; the checkout's hooks and config play no part.

        The fetch runs in staging with staging's own configuration. The checkout is only a source of objects.
        """
        self._run_git(["fetch", "--quiet", "--no-tags", "--", str(self._repos[repo]), *refspecs], cwd=staging)

    def _resolve(self, staging: Path, ref: str) -> str:
        return self._run_git(["rev-parse", "--verify", "--quiet", ref], cwd=staging).strip()

    def _held_on_remote(self, staging: Path, branch: str) -> str:
        """Return the commit the remote held for *branch* when the broker last saw it, or ``""`` if it never did.

        "Last saw" is the last ``fetch`` request or the broker's own last push of *branch*: the two things that
        update a remote-tracking ref in a clone. An empty value is a lease that expects the branch to be absent,
        so creating it still loses a race with someone else creating it.
        """
        listing = self._run_git(
            ["for-each-ref", "--format=%(objectname)", f"{BROKER_REMOTE_REFS_NAMESPACE}/heads/{branch}"], cwd=staging
        )
        return listing.strip()

    def _record_pushed(self, staging: Path, branch: str, sha: str) -> None:
        """Record *sha* as what the remote now holds for *branch*, as a clone does for its remote-tracking ref."""
        self._run_git(["update-ref", f"{BROKER_REMOTE_REFS_NAMESPACE}/heads/{branch}", sha], cwd=staging)

    def _scan_in_staging(self, repo: str, staging: Path, src: str) -> None:
        """Repeat the FR-9 scan of *src* in staging with the scanner this broker verified at start.

        Every upload calls this before it pushes, so a tag object's message is scanned wherever the object is
        pushed from, a tag ref or a checkpoint ref.

        Raises:
            SecretFindings: The commits the remote lacks, their messages, or a tag message hold a secret.
            SecretScanProblem: The scanner is unavailable or its result cannot be trusted.
        """
        from devbench.github.git_ops import GitOpsService  # git_ops imports this module at load time

        self._require_verified_scanner()
        self._scan_tag_messages(staging, src)
        listing = self._run_git(["ls-remote", self._remote_url(repo)], cwd=staging, remote=True)
        GitOpsService().scan_against_listing(staging, src, lambda: listing)

    def _scan_tag_messages(self, staging: Path, tag_id: str) -> None:
        """Scan the message of the tag object *tag_id* and of every tag it points to, down to a commit.

        The commit scan reads commits, so it never sees a tag's own message, and it returns early when the tag
        points at a commit the remote already holds. A tag object's message leaves the machine with it, so each
        is scanned as a commit message is. :meth:`_scan_in_staging` calls this for every upload, so a commit
        (which ends the chain at once) costs one ``git cat-file``.

        Raises:
            SecretFindings: A tag message holds a secret.
            SecretScanError: An object in the chain cannot be read, a tag message is not valid UTF-8, or the
                chain ends at a tree or a blob.
        """
        object_id = tag_id
        while True:
            try:
                kind = self._run_git(["cat-file", "-t", object_id], cwd=staging).strip()
                if kind == "commit":
                    return
                if kind != "tag":
                    raise secret_scan.SecretScanError(f"the tag points at a {kind}, not a commit")
                header, _, message = self._run_git(["cat-file", "tag", object_id], cwd=staging).partition("\n\n")
            except RuntimeError as exc:
                raise secret_scan.SecretScanError("a tag object cannot be read") from exc
            except UnicodeDecodeError as exc:
                raise secret_scan.SecretScanError("a tag message is not valid UTF-8") from exc
            self._refuse_secret_text(message, secret_scan.SOURCE_COMMIT_MESSAGE)
            target = header.partition("\n")[0].removeprefix("object ")
            if secret_scan.OBJECT_ID_RE.match(target) is None:
                raise secret_scan.SecretScanError("a tag object names no target")
            object_id = target

    def _push_from_staging(self, repo: str, kind: str, ref: str, expected_sha: str) -> None:
        full_ref = f"refs/tags/{ref}" if kind == "tag" else f"refs/heads/{ref}"
        with self._staging(repo) as staging:
            # Read before the scan's own sync: a lease protects what the last fetch saw, not what the remote
            # holds now, or a commit pushed since that fetch would be overwritten.
            lease = [f"--force-with-lease={full_ref}:{self._held_on_remote(staging, ref)}"] if kind == "lease" else []
            self._sync_remote(repo, staging, BROKER_SCAN_REFS_NAMESPACE)
            self._fetch_from_checkout(repo, staging, [f"+{full_ref}:{full_ref}"])
            if self._resolve(staging, full_ref) != expected_sha:
                raise secret_scan.SecretScanError("push source changed after scan")
            self._scan_in_staging(repo, staging, expected_sha)
            self._run_git(
                ["push", "--quiet", *lease, self._remote_url(repo), f"{expected_sha}:{full_ref}"],
                cwd=staging,
                remote=True,
            )
            if kind != "tag":
                self._record_pushed(staging, ref, expected_sha)

    def _mirror_from_staging(self, repo: str, unit_ids: Sequence[str], snapshot: str) -> None:
        refs = [checkpoint_ref(unit_id) for unit_id in unit_ids]
        with self._staging(repo) as staging:
            self._sync_remote(repo, staging, BROKER_SCAN_REFS_NAMESPACE)
            self._fetch_from_checkout(repo, staging, [f"+{ref}:{ref}" for ref in refs])
            for ref in refs:
                if self._resolve(staging, ref) != snapshot:
                    raise secret_scan.SecretScanError(f"the checkpoint ref {ref} does not hold the snapshot scanned")
            self._scan_in_staging(repo, staging, snapshot)
            self._run_git(
                ["push", "--quiet", self._remote_url(repo), *[f"+{snapshot}:{ref}" for ref in refs]],
                cwd=staging,
                remote=True,
            )

    def _delete_from_staging(self, repo: str, unit_id: str) -> None:
        with self._staging(repo) as staging:
            self._run_git(
                ["push", "--quiet", self._remote_url(repo), "--delete", checkpoint_ref(unit_id)],
                cwd=staging,
                remote=True,
            )

    def _fetch_into_staging(self, repo: str, ref: str) -> str:
        with self._staging(repo) as staging:
            self._sync_remote(repo, staging, BROKER_REMOTE_REFS_NAMESPACE, None if ref == "*" else ref)
            return str(staging)

    def _list_remote(self, repo: str, patterns: Sequence[str]) -> str:
        with self._staging(repo) as staging:
            return self._run_git(["ls-remote", self._remote_url(repo), *patterns], cwd=staging, remote=True)


# ---------------------------------------------------------------------------
# Failures over the wire
# ---------------------------------------------------------------------------


def _refused_failure(_broker: Broker, exc: BrokerRefusedError) -> tuple[int, dict[str, object]]:
    return exc.status, {"kind": "refused", "op": exc.op, "message": exc.reason}


def _findings_failure(_broker: Broker, exc: secret_scan.SecretFindings) -> tuple[int, dict[str, object]]:
    return HTTPStatus.UNPROCESSABLE_ENTITY, {
        "kind": "secret_findings",
        "source": exc.source,
        "findings": [asdict(finding) for finding in exc.findings],
        "message": str(exc),
    }


def _unavailable_scanner_failure(
    broker: Broker, exc: secret_scan.SecretScanUnavailable
) -> tuple[int, dict[str, object]]:
    return HTTPStatus.UNPROCESSABLE_ENTITY, {"kind": "secret_scan_unavailable", "message": broker.redact(str(exc))}


def _scan_error_failure(broker: Broker, exc: secret_scan.SecretScanError) -> tuple[int, dict[str, object]]:
    reason = broker.redact(str(exc)).removeprefix(_SCAN_ERROR_PREFIX)
    return HTTPStatus.UNPROCESSABLE_ENTITY, {"kind": "secret_scan_error", "message": reason}


def _timeout_failure(_broker: Broker, exc: subprocess.TimeoutExpired) -> tuple[int, dict[str, object]]:
    return HTTPStatus.GATEWAY_TIMEOUT, {"kind": "timeout", "timeout": exc.timeout, "message": "the command timed out"}


def _runtime_failure(broker: Broker, exc: RuntimeError) -> tuple[int, dict[str, object]]:
    return HTTPStatus.INTERNAL_SERVER_ERROR, {"kind": "runtime_error", "message": broker.redact(str(exc))}


#: Each failure the broker reports by name, with the function that builds its answer. The first match wins.
_FAILURE_ENCODERS: tuple[tuple[type[Exception], Callable[[Any, Any], tuple[int, dict[str, object]]]], ...] = (
    (BrokerRefusedError, _refused_failure),
    (secret_scan.SecretFindings, _findings_failure),
    (secret_scan.SecretScanUnavailable, _unavailable_scanner_failure),
    (secret_scan.SecretScanError, _scan_error_failure),
    (subprocess.TimeoutExpired, _timeout_failure),
    (RuntimeError, _runtime_failure),
)


def encode_failure(broker: Broker, exc: Exception) -> tuple[int, dict[str, object]]:
    """Map a failed operation to ``(http status, error object)``. Nothing in it carries the token."""
    for exc_type, build in _FAILURE_ENCODERS:
        if isinstance(exc, exc_type):
            return build(broker, exc)
    logger.error("broker operation failed unexpectedly: %s", type(exc).__name__, exc_info=exc)
    return HTTPStatus.INTERNAL_SERVER_ERROR, {
        "kind": "internal",
        "message": "the broker failed to run the operation; see its log",
    }


def decode_failure(op: str, status: int, error: Mapping[str, Any]) -> Exception:
    """Rebuild the exception :func:`encode_failure` described, so a client fails as the in-process path would."""
    kind = error.get("kind")
    message = str(error.get("message", ""))
    if kind == "refused":
        return BrokerRefusedError(str(error.get("op", op)), message, status=status)
    if kind == "secret_findings":
        findings = [secret_scan.Finding(**finding) for finding in error.get("findings", [])]
        return secret_scan.SecretFindings(findings, str(error.get("source", secret_scan.SOURCE_PUSH_RANGE)))
    if kind == "secret_scan_unavailable":
        return secret_scan.SecretScanUnavailable(message)
    if kind == "secret_scan_error":
        return secret_scan.SecretScanError(message)
    if kind == "timeout":
        return subprocess.TimeoutExpired(op, float(error.get("timeout") or 0))
    return RuntimeError(message)


# ---------------------------------------------------------------------------
# The server `devbench start` hosts
# ---------------------------------------------------------------------------

_LOG_SAFE_RE = re.compile(r"[^A-Za-z0-9_-]")


def _log_safe(name: str) -> str:
    """A request-supplied name made safe to put in a log line."""
    return _LOG_SAFE_RE.sub("?", name)[:BROKER_LOGGED_NAME_MAX_CHARS]


class _BrokerHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """A threaded HTTP server on a Unix socket: one thread per request, never left running at exit."""

    daemon_threads = True


def _handler_class(broker: Broker, key: str) -> type[http.server.BaseHTTPRequestHandler]:
    """Build the request handler bound to *broker* and the per-run *key*."""

    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = "devbench-broker"
        error_content_type = "application/json"
        timeout = BROKER_HANDLER_READ_TIMEOUT_SECONDS

        def log_message(self, fmt: str, *args: object) -> None:
            """Never write request lines to stderr: they are noise, and a request line could name a secret."""

        def _reply(self, status: int, payload: Mapping[str, object]) -> None:
            body = broker.redact(json.dumps(payload)).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _refuse(self, op: str, reason: str, status: int) -> None:
            refusal = broker.refuse(op, reason, status=status)
            self._reply(status, {"ok": False, "error": {"kind": "refused", "op": op, "message": refusal.reason}})

        def _declared_length(self) -> int | None:
            """The request's ``Content-Length``, or ``None`` when it is not a non-negative integer."""
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return None
            return length if length >= 0 else None

        def _parse_object(self, op: str, raw: bytes) -> dict[str, object] | None:
            """Decode *raw* as a JSON object, or answer the refusal and return ``None``."""
            try:
                body = json.loads(raw or b"{}")
            except (ValueError, RecursionError):
                self._refuse(op, "the request body is not valid JSON", HTTPStatus.BAD_REQUEST)
                return None
            if not isinstance(body, dict):
                self._refuse(op, "the request body must be a JSON object", HTTPStatus.BAD_REQUEST)
                return None
            return body

        def _serve(self, method: str) -> None:
            op = _log_safe(self.path.lstrip("/"))
            length = self._declared_length()
            # The body is read before any answer so a refusal never closes the socket under a client that is
            # still sending; a body over the limit is never read.
            try:
                raw = self.rfile.read(length) if length is not None and length <= BROKER_MAX_REQUEST_BYTES else b""
            except TimeoutError:
                broker.refuse(op, "the request was not received in time")
                self.close_connection = True
                return
            presented = self.headers.get(BROKER_KEY_HEADER, "")
            if not hmac.compare_digest(presented.encode("utf-8"), key.encode("utf-8")):
                self._refuse(op, "missing or wrong key", HTTPStatus.FORBIDDEN)
            elif method != "POST":
                self._refuse(op, f"method {_log_safe(method)} is not allowed; use POST", HTTPStatus.BAD_REQUEST)
            elif length is None:
                self._refuse(op, "Content-Length is not a non-negative integer", HTTPStatus.BAD_REQUEST)
            elif length > BROKER_MAX_REQUEST_BYTES:
                self._refuse(
                    op, f"the request body is larger than {BROKER_MAX_REQUEST_BYTES} bytes", HTTPStatus.BAD_REQUEST
                )
            else:
                request = self._parse_object(op, raw)
                if request is not None:
                    self._execute(op, request)

        def _execute(self, op: str, request: dict[str, object]) -> None:
            """Run the operation and answer its result or its failure; nothing is raised into the server thread."""
            try:
                result = broker.execute(op, request)
            except BrokerRefusedError as exc:
                self._reply(exc.status, {"ok": False, "error": encode_failure(broker, exc)[1]})
            except Exception as exc:
                status, error = encode_failure(broker, exc)
                self._reply(status, {"ok": False, "error": error})
            else:
                self._reply(HTTPStatus.OK, {"ok": True, "result": result})

        def do_POST(self) -> None:
            self._serve("POST")

        def do_GET(self) -> None:
            self._serve("GET")

        def do_PUT(self) -> None:
            self._serve("PUT")

        def do_DELETE(self) -> None:
            self._serve("DELETE")

        def do_PATCH(self) -> None:
            self._serve("PATCH")

    return Handler


class BrokerServer:
    """Hosts a :class:`Broker` on a Unix socket for the commands an agent session runs.

    ``devbench start`` creates one before it launches the SDK and stops it on every exit path. The socket is
    owner-only (mode 0600) in a run directory created mode 0755 (narrowed by the umask), and every request must
    carry the per-run key.
    Agents run as the same operating-system user, in a sandbox that hides every GitHub credential and cannot write the
    socket's directory or the staging repositories; the directory is separate from every checkout. See
    ``docs/git-ops-modes.md``, "Who can push". A context manager: ``with BrokerServer(broker) as running: ...``.

    The Docker proxy of the session (:class:`devbench.docker_proxy.DockerProxy`) is a sibling of this server, not a
    part of it: it listens in the same run directory, starts under ``git_ops.local_only`` too, and is stopped by the
    same exit stack. See ``docs/cli-reference.md``, "Broker state directory".
    """

    def __init__(self, broker: Broker, *, session: str | None = None) -> None:
        self._broker = broker
        self.socket = socket_path(broker.state_home, broker.workspace_root, session)
        self.key = secrets.token_urlsafe(BROKER_KEY_BYTES)
        self._server: _BrokerHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def environment(self) -> dict[str, str]:
        """The variables an agent session needs to reach this broker: the socket and the key."""
        return {BROKER_SOCKET_ENV_VAR: str(self.socket), BROKER_KEY_ENV_VAR: self.key}

    def __enter__(self) -> BrokerServer:
        self.start()
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        self.stop()

    def start(self) -> None:
        """Verify the scanner, bind the socket and serve; log ``[BROKER_STARTED]``.

        Raises:
            RuntimeError: Already started, another broker serves the socket, or the socket cannot be bound.
            SecretScanUnavailable: gitleaks is absent or not the pinned version; nothing is bound.
        """
        if self._server is not None:
            raise RuntimeError("the broker is already started")
        self._broker.verify_scanner()
        prepare_socket_directory(self.socket, "broker")
        server = bind_owner_only(
            self.socket, "broker", lambda path: _BrokerHTTPServer(path, _handler_class(self._broker, self.key))
        )
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": BROKER_STOP_POLL_SECONDS},
            name="devbench-broker",
            daemon=True,
        )
        self._thread.start()
        logger.info("[BROKER_STARTED] %s", self.socket)

    def stop(self) -> None:
        """Stop serving, remove the socket and log ``[BROKER_STOPPED]``. Safe to call more than once."""
        server, thread = self._server, self._thread
        if server is None:
            return
        self._server = None
        self._thread = None
        server.shutdown()
        server.server_close()
        if thread is not None:
            thread.join()
        self.socket.unlink(missing_ok=True)
        logger.info("[BROKER_STOPPED]")


# ---------------------------------------------------------------------------
# The client a session's commands use
# ---------------------------------------------------------------------------


class UnixHTTPConnection(http.client.HTTPConnection):
    """``http.client`` over a Unix socket, so no new dependency and no loopback TCP (P-69)."""

    def __init__(self, socket_file: str, timeout: float = BROKER_REQUEST_TIMEOUT_SECONDS) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_file = socket_file

    def connect(self) -> None:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(self.timeout)
        try:
            connection.connect(self._socket_file)
        except OSError:
            connection.close()
            raise
        self.sock = connection


class RemoteBroker(BrokerOperations):
    """The typed operations over HTTP on the broker's Unix socket.

    An unreachable broker raises :class:`BrokerUnavailableError`; there is no fallback to a direct ``git``
    or ``gh`` call.
    """

    def __init__(self, socket_file: str, key: str) -> None:
        self._socket = socket_file
        self._key = key

    def _call(self, op: str, request: dict[str, object], *, timeout: int | None = None) -> Any:
        deadline = BROKER_REQUEST_TIMEOUT_SECONDS
        if timeout is not None:
            deadline = max(deadline, timeout + BROKER_RESPONSE_GRACE_SECONDS)
        status, raw = self._post(op, request, deadline)
        try:
            answer = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise BrokerUnavailableError(self._socket, f"the answer to {op} is not valid JSON") from exc
        if not isinstance(answer, dict):
            raise BrokerUnavailableError(self._socket, f"the answer to {op} is not a JSON object")
        if answer.get("ok") is True:
            result = answer.get("result")
            if op == "gh" and not isinstance(result, dict):
                raise BrokerUnavailableError(self._socket, "the broker answered a gh request with no result")
            return result
        error = answer.get("error")
        raise decode_failure(op, status, error if isinstance(error, dict) else {})

    def _post(self, op: str, request: Mapping[str, object], deadline: float) -> tuple[int, bytes]:
        """POST *request* to ``/<op>`` and return ``(status, body)``; any transport failure is unavailability."""
        connection = UnixHTTPConnection(self._socket, timeout=deadline)
        try:
            # A broker that refuses an oversized body answers and closes while the body is still being sent: its
            # answer is already waiting, so read it rather than report the broker unavailable.
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                connection.request(
                    "POST",
                    f"/{op}",
                    body=json.dumps(request).encode("utf-8"),
                    headers={"Content-Type": "application/json", BROKER_KEY_HEADER: self._key},
                )
            response = connection.getresponse()
            return response.status, response.read()
        except (OSError, http.client.HTTPException) as exc:
            raise BrokerUnavailableError(self._socket, f"{type(exc).__name__}: {exc}") from exc
        finally:
            connection.close()


def client() -> BrokerOperations:
    """Return the client for this process: the HTTP client in an agent session, the in-process broker elsewhere.

    ``DEVBENCH_BROKER_SOCKET`` set (any process started inside an agent session): a :class:`RemoteBroker`;
    an unreachable broker raises :class:`BrokerUnavailableError` on the first call and nothing falls back.
    Unset (the operator's own shell, ``devbench start`` itself, and ``make start-interactive``, which hosts no
    broker): the same operations run in process on a :class:`Broker` built from the configuration, with whatever
    GitHub token the process can read (the token file, then ``GH_TOKEN``). An agent session started by ``devbench
    start`` holds no such token (its environment has none and the sandbox hides the token file), so an agent that
    unsets the socket variable reaches the in-process path with nothing to read and fails before any remote
    operation. See ``docs/git-ops-modes.md``, "Who can push".

    Raises:
        BrokerUnavailableError: The socket is set but ``DEVBENCH_BROKER_KEY`` is not.
        RuntimeError: In process, no GitHub token is configured.
    """
    socket_file = os.environ.get(BROKER_SOCKET_ENV_VAR, "")
    if not socket_file:
        return Broker.from_environment()
    key = os.environ.get(BROKER_KEY_ENV_VAR, "")
    if not key:
        raise BrokerUnavailableError(socket_file, f"{BROKER_KEY_ENV_VAR} is not set")
    return RemoteBroker(socket_file, key)
