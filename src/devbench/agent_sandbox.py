"""The sandbox every agent session runs in (spec 2 FR-16): the policy, the hidden locations and the preflight.

``devbench start`` passes the policy built here to Claude Code as ``settings``. Claude Code then runs the commands of
every agent tier (the orchestrator, the executor, the judges, the security reviewer and any subagent) in an operating
system sandbox that hides the places a GitHub credential lives, denies the GitHub API hosts and limits writes. This
module owns:

* the one list of hidden locations, which the policy, the refusal rule of ``agent_sandbox.allow_write`` and the
  credential sweep all read (:func:`hidden_read_paths`): besides the credential files it holds the socket directories
  of git's credential cache and the sockets that the credential variables name;
* the git configuration files that agent commands and the file tools cannot write (:func:`git_config_files`);
* the policy itself, one plain ``dict`` for both platforms (:func:`build_policy`) and its hash (:func:`policy_hash`);
  its file tool rules deny reading the whole of ``/proc``, where the environment of every process of the user can be
  read;
* the private per-run directory and its empty ``DOCKER_CONFIG`` (:func:`run_directory`);
* the Linux preflight, which looks for ``bwrap`` and ``socat`` and then really tries to start the sandbox
  (:func:`preflight_errors`);
* the overlap rule that refuses a writable path on top of a protected location (:func:`refused_overlap`).

The module imports only the standard library and :mod:`devbench.constants`, so the configuration loader can use the
refusal rule without importing the broker, which imports the configuration. There is no key, flag or function here
that turns the sandbox off or adds a readable path, a socket or a domain.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import platform
import shutil
import subprocess
import tempfile
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from devbench.constants import (
    AGENT_CREDENTIAL_SOCKET_ENV_VARS,
    AGENT_DOCKER_CONFIG_DIR_NAME,
    AGENT_RUN_DIR_PREFIX,
    AGENT_RUN_DIR_REMOVE_FAILED_LOG_FORMAT,
    AGENT_SANDBOX_DENIED_DOMAINS,
    AGENT_SANDBOX_LINUX_DOC,
    AGENT_SANDBOX_LINUX_TOOLS,
    AGENT_SANDBOX_MISSING_TOOL_TEMPLATE,
    AGENT_SANDBOX_POLICY_HASH_LENGTH,
    AGENT_SANDBOX_PROBE_TIMEOUT_SECONDS,
    AGENT_SANDBOX_TRIAL_ARGS,
    AGENT_SANDBOX_TRIAL_EXIT_TEMPLATE,
    AGENT_SANDBOX_TRIAL_FAILED_TEMPLATE,
    AGENT_SANDBOX_TRIAL_TIMEOUT_TEMPLATE,
    BROKER_DOCKER_SOCKET_FILE_NAME,
    BROKER_STATE_DIR_NAME,
    GH_TOKEN_FILE_DEFAULT_NAME,
    OPERATOR_GITLEAKS_RULES_SUBPATH,
)

PLATFORM_DARWIN = "Darwin"
PLATFORM_LINUX = "Linux"

# Home-relative locations that hold a credential, in the order of the spec's table: the token file comes first (it is
# resolved from the environment), then these, then ``$XDG_RUNTIME_DIR`` and the two system Docker sockets, then the
# Docker daemon locations of the other runtimes and the socket directories of git's credential cache.
_HIDDEN_HOME_RELATIVE_HEAD: tuple[str, ...] = (
    ".config/gh",
    ".git-credentials",
    ".config/git/credentials",
    ".netrc",
    ".ssh",
    ".gcm",
    ".docker/config.json",
    ".local/share/gh",
    "Library/Keychains",
)
_HIDDEN_SYSTEM_SOCKETS: tuple[str, ...] = ("/var/run/docker.sock", "/run/docker.sock")
_HIDDEN_HOME_RELATIVE_TAIL: tuple[str, ...] = (
    ".docker/run",
    ".colima",
    ".orbstack/run",
    ".rd",
    ".git-credential-cache",
    ".cache/git/credential",
)

# The tool caches that agent commands may write, relative to the home directory.
_WRITABLE_HOME_RELATIVE: tuple[str, ...] = (".cache", ".local/share/uv", ".npm", ".asdf", "go", ".cargo")

# The git configuration files of the user that agent commands cannot write, relative to the home directory. A
# ``$XDG_CONFIG_HOME`` that differs from ``~/.config`` adds the file under it.
_GIT_CONFIG_HOME_RELATIVE: tuple[str, ...] = (".gitconfig", ".config/git/config")
_GIT_CONFIG_XDG_RELATIVE = "git/config"
_GIT_CREDENTIAL_CACHE_XDG_RELATIVE = "git/credential"
_XDG_STATE_HOME = "XDG_STATE_HOME"
_XDG_RUNTIME_DIR = "XDG_RUNTIME_DIR"
_XDG_CACHE_HOME = "XDG_CACHE_HOME"
_XDG_CONFIG_HOME = "XDG_CONFIG_HOME"
_TOKEN_FILE_VARIABLE = "DEVBENCH_GH_TOKEN_FILE"
_DEFAULT_STATE_RELATIVE = (".local", "state")
_PROC_RULE = "Read(//proc/**)"
_OWNER_ONLY_DIRECTORY_MODE = 0o700
_BWRAP = AGENT_SANDBOX_LINUX_TOOLS[0][0]


def _require_absolute(path: Path, role: str) -> Path:
    if not path.is_absolute():
        raise ValueError(f"the sandbox policy needs an absolute path for {role}, got {str(path)!r}")
    return path


def _unique(paths: Iterable[Path]) -> list[str]:
    """Return *paths* resolved through every link, as strings, each once, in first-seen order.

    The runtime binds over each path in a mount namespace whose root is a read-only copy of the host's, and ``bwrap``
    cannot create a mount point behind an absolute link: with ``/var/run`` a link to ``/run``, a rule for
    ``/var/run/docker.sock`` stops every session from starting on a host that has Docker. The resolved path is the
    same file and works on both platforms.
    """
    seen: dict[str, None] = {}
    for path in paths:
        seen.setdefault(str(path.resolve(strict=False)), None)
    return list(seen)


def state_directory(home: Path, env: Mapping[str, str]) -> Path:
    """Return the broker's state directory: ``devbench`` under ``$XDG_STATE_HOME`` (default ``~/.local/state``).

    The staging root and the run directory of every workspace sit below it.

    Raises:
        ValueError: ``XDG_STATE_HOME`` is set to a relative path, which the XDG specification forbids.
    """
    configured = env.get(_XDG_STATE_HOME, "")
    if not configured:
        return home.joinpath(*_DEFAULT_STATE_RELATIVE, BROKER_STATE_DIR_NAME)
    base = Path(configured)
    if not base.is_absolute():
        raise ValueError(f"{_XDG_STATE_HOME} must be an absolute path, got {configured!r}")
    return base / BROKER_STATE_DIR_NAME


def token_file_path(home: Path, env: Mapping[str, str]) -> Path:
    """Return the resolved GitHub token file: ``DEVBENCH_GH_TOKEN_FILE`` when set and non-empty, else the default."""
    configured = env.get(_TOKEN_FILE_VARIABLE, "")
    return (Path(configured) if configured else home / GH_TOKEN_FILE_DEFAULT_NAME).resolve(strict=False)


def _absolute_variable(env: Mapping[str, str], name: str) -> Path | None:
    """Return the path variable *name* holds in *env*, or ``None`` when it is unset, empty or relative.

    An empty path would hide the working directory and a relative one means nothing outside a working directory, so
    all of them count as not set.
    """
    value = env.get(name, "")
    return Path(value) if value and Path(value).is_absolute() else None


def _lies_in(path: Path, listed: Iterable[Path]) -> bool:
    """Return whether *path* equals or lies inside one of *listed*, after resolving links."""
    resolved = path.resolve(strict=False)
    for entry in listed:
        target = entry.resolve(strict=False)
        if resolved == target or target in resolved.parents:
            return True
    return False


def hidden_read_paths(home: Path, env: Mapping[str, str]) -> list[Path]:
    """Return every location hidden from agent commands and file tools, in the order of the spec's table.

    This is the single list: the policy's ``denyRead``, the refusal rule of ``agent_sandbox.allow_write`` and the
    credential sweep's exclusions all read it. In order: the token file, the credential locations of the home
    directory, ``$XDG_RUNTIME_DIR``, the two system Docker sockets, the daemon locations of the other Docker runtimes,
    the socket directories of git's credential cache (``~/.git-credential-cache`` and ``~/.cache/git/credential``),
    ``$XDG_CACHE_HOME/git/credential``, then the socket that each of the credential socket variables names, in the
    order of :data:`~devbench.constants.AGENT_CREDENTIAL_SOCKET_ENV_VARS`.

    A variable that is unset, empty or relative adds nothing, because an empty path would hide the working directory.
    A path that equals or lies inside an entry already listed is not listed again; the entry hides it.
    """
    runtime_dir = _absolute_variable(env, _XDG_RUNTIME_DIR)
    listed = [
        token_file_path(home, env),
        *(home / relative for relative in _HIDDEN_HOME_RELATIVE_HEAD),
        *([] if runtime_dir is None else [runtime_dir]),
        *(Path(socket) for socket in _HIDDEN_SYSTEM_SOCKETS),
        *(home / relative for relative in _HIDDEN_HOME_RELATIVE_TAIL),
    ]
    cache_home = _absolute_variable(env, _XDG_CACHE_HOME)
    candidates = [
        *([] if cache_home is None else [cache_home / _GIT_CREDENTIAL_CACHE_XDG_RELATIVE]),
        *(_absolute_variable(env, name) for name in AGENT_CREDENTIAL_SOCKET_ENV_VARS),
    ]
    for candidate in candidates:
        if candidate is not None and not _lies_in(candidate, listed):
            listed.append(candidate)
    return listed


def git_config_files(home: Path, env: Mapping[str, str]) -> list[Path]:
    """Return the git configuration files of the user that agent commands and the file tools cannot write.

    ``~/.gitconfig`` and ``~/.config/git/config``, then ``$XDG_CONFIG_HOME/git/config`` when that variable is set to an
    absolute path that differs from ``~/.config``. Git reads all three, and a ``credential.helper`` written into one
    runs with the token the next time the broker or the operator uses git.
    """
    files = [home / relative for relative in _GIT_CONFIG_HOME_RELATIVE]
    config_home = _absolute_variable(env, _XDG_CONFIG_HOME)
    if config_home is not None and (extra := config_home / _GIT_CONFIG_XDG_RELATIVE) not in files:
        files.append(extra)
    return files


def protected_paths(home: Path, env: Mapping[str, str]) -> list[Path]:
    """Return the locations a writable path must not overlap, whatever the workspace.

    The hidden locations, the broker's state directory (the staging root and the run directory of every workspace
    are inside it) and the git configuration files.
    """
    return [*hidden_read_paths(home, env), state_directory(home, env), *git_config_files(home, env)]


def overlaps(first: Path, second: Path, *, ignore_case: bool = False) -> bool:
    """Return whether *first* equals, contains or lies inside *second*, after resolving links and ``..``.

    With *ignore_case* the resolved paths are compared after ``str.casefold()``: the default file system of macOS
    treats ``~/.SSH`` and ``~/.ssh`` as one directory.
    """
    left = first.resolve(strict=False)
    right = second.resolve(strict=False)
    if ignore_case:
        left, right = Path(str(left).casefold()), Path(str(right).casefold())
    return left == right or left in right.parents or right in left.parents


def refused_overlap(path: Path, home: Path, env: Mapping[str, str], *, system: str | None = None) -> Path | None:
    """Return the first protected location that *path* overlaps, or ``None`` when it overlaps none.

    Args:
        path: The path to check.
        home: The home directory the protected locations are relative to.
        env: The environment the protected locations are read from.
        system: ``platform.system()``; ``None`` means the machine's own. On ``Darwin`` the comparison ignores case.
    """
    ignore_case = (system or platform.system()) == PLATFORM_DARWIN
    for protected in protected_paths(home, env):
        if overlaps(path, protected, ignore_case=ignore_case):
            return protected
    return None


def _permission_path(path: str) -> str:
    """Return *path* as a permission rule names an absolute path: with a second leading slash."""
    return f"/{path}"


def _permission_rules(deny_read: Sequence[str], deny_write: Sequence[str]) -> list[str]:
    """Return the ``Read`` and ``Edit`` deny rules that cover the file tools, which run outside the sandbox."""
    rules: list[str] = []
    for path in deny_read:
        rules.extend([f"Read({_permission_path(path)})", f"Read({_permission_path(path)}/**)"])
    rules.append(_PROC_RULE)
    for path in [*deny_read, *deny_write]:
        rules.extend([f"Edit({_permission_path(path)})", f"Edit({_permission_path(path)}/**)"])
    return rules


def build_policy(
    *,
    system: str,
    home: Path,
    env: Mapping[str, str],
    workspace_root: Path,
    checkouts: Sequence[Path],
    temp_dir: Path,
    allow_write: Sequence[str],
    staging_root: Path,
    run_dir: Path,
    broker_socket: Path | None,
    denied_env_names: Sequence[str],
) -> dict[str, Any]:
    """Return the settings that make a Claude Code session run in the agent sandbox, as one plain ``dict``.

    The same dict serves both platforms; only the Unix socket rule differs (macOS lists the broker's socket and the
    Docker socket of the run directory, Linux cannot scope sockets by path and allows them all). Every path is absolute,
    resolved through its links (see :func:`_unique`) and appears once; sandbox lists take ``/abs`` and permission
    rules ``//abs``. Agent commands and the file tools cannot write the git configuration files
    (:func:`git_config_files`), and the file tools cannot read any file under ``/proc``.

    Args:
        system: ``platform.system()``: ``Darwin`` or ``Linux``.
        home: The home directory the hidden locations are relative to.
        env: The environment the token file, ``$XDG_RUNTIME_DIR``, ``$XDG_CACHE_HOME``, ``$XDG_CONFIG_HOME`` and the
            credential socket variables are read from.
        workspace_root: The workspace; writable, and the owner of the operator rules file that stays unwritable.
        checkouts: Each repository's resolved checkout path; writable.
        temp_dir: The system temp directory; writable.
        allow_write: ``agent_sandbox.allow_write``, appended to the writable paths.
        staging_root: The broker's staging root; readable, never writable.
        run_dir: The broker's run directory; never writable.
        broker_socket: The broker's socket, or ``None`` under ``git_ops.local_only``.
        denied_env_names: The variable names Claude Code removes from the commands it runs.

    Raises:
        ValueError: A path is relative, or an ``allow_write`` entry overlaps a hidden or protected location.
    """
    deny_read = hidden_read_paths(home, env)
    deny_write = [
        staging_root,
        run_dir,
        workspace_root / OPERATOR_GITLEAKS_RULES_SUBPATH,
        *git_config_files(home, env),
    ]
    allowed = [
        workspace_root,
        *checkouts,
        temp_dir,
        *(home / relative for relative in _WRITABLE_HOME_RELATIVE),
        *(Path(entry) for entry in allow_write),
    ]
    for role, paths in (("denyRead", deny_read), ("denyWrite", deny_write), ("allowWrite", allowed)):
        for path in paths:
            _require_absolute(path, role)
    for entry in allow_write:
        for protected in [*deny_read, *deny_write, state_directory(home, env)]:
            if overlaps(Path(entry), protected, ignore_case=system == PLATFORM_DARWIN):
                raise ValueError(f"agent_sandbox.allow_write path '{entry}' overlaps the protected path '{protected}'")
    deny_read_list = _unique(deny_read)
    deny_write_list = _unique(deny_write)
    network: dict[str, Any] = {"deniedDomains": list(AGENT_SANDBOX_DENIED_DOMAINS)}
    if system == PLATFORM_DARWIN:
        sockets = [] if broker_socket is None else [broker_socket, run_dir / BROKER_DOCKER_SOCKET_FILE_NAME]
        network["allowUnixSockets"] = _unique(sockets)
    else:
        network["allowAllUnixSockets"] = True
    return {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "excludedCommands": [],
            "network": network,
            "filesystem": {
                "denyRead": deny_read_list,
                "allowWrite": _unique(allowed),
                "denyWrite": deny_write_list,
            },
            "credentials": {"envVars": [{"name": name, "mode": "deny"} for name in denied_env_names]},
        },
        "permissions": {"deny": _permission_rules(deny_read_list, deny_write_list)},
    }


def policy_hash(policy: Mapping[str, Any]) -> str:
    """Return the first characters of the SHA-256 of *policy* as compact JSON with sorted keys."""
    canonical = json.dumps(policy, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:AGENT_SANDBOX_POLICY_HASH_LENGTH]


def _restore_owner_access(root: Path) -> None:
    """Give the owner full access to every real directory of the tree at *root*, each parent before its children.

    A command of the run may leave a directory that nobody can list, and ``shutil.rmtree`` cannot remove what it cannot
    list. A link is skipped, never followed, so no mode outside the tree changes.
    """
    pending = [root]
    while pending:
        directory = pending.pop()
        if directory.is_symlink() or not directory.is_dir():
            continue
        directory.chmod(_OWNER_ONLY_DIRECTORY_MODE)
        pending.extend(directory.iterdir())


@contextlib.contextmanager
def run_directory() -> Iterator[Path]:
    """Create the private directory of one run, with an empty Docker configuration directory inside, and remove it.

    ``DOCKER_CONFIG`` names the inner directory, so the Docker CLI reads none of the operator's registry logins. The
    directory is created in the system temp directory (already writable in the sandbox) and removed on every exit path,
    after an attempt to restore the owner's access to every directory under it (a restore that fails does not stop the
    removal). A removal that fails is logged and never raised: it must not stop the broker or the stop notification
    that ``devbench start`` runs after it.
    """
    root = Path(tempfile.mkdtemp(prefix=AGENT_RUN_DIR_PREFIX))
    try:
        (root / AGENT_DOCKER_CONFIG_DIR_NAME).mkdir(mode=_OWNER_ONLY_DIRECTORY_MODE)
        yield root
    finally:
        with contextlib.suppress(OSError):
            _restore_owner_access(root)
        try:
            shutil.rmtree(root)
        except OSError as exc:
            logging.getLogger(__name__).error(AGENT_RUN_DIR_REMOVE_FAILED_LOG_FORMAT, root, exc)


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def _trial_error(bwrap: str) -> str | None:
    """Run ``bwrap`` once with the namespaces the sandbox needs and return why it failed, or ``None`` when it works."""
    try:
        completed = subprocess.run(
            [bwrap, *AGENT_SANDBOX_TRIAL_ARGS],
            capture_output=True,
            text=True,
            timeout=AGENT_SANDBOX_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return AGENT_SANDBOX_TRIAL_TIMEOUT_TEMPLATE.format(
            seconds=AGENT_SANDBOX_PROBE_TIMEOUT_SECONDS, doc=AGENT_SANDBOX_LINUX_DOC
        )
    except OSError as exc:
        return AGENT_SANDBOX_TRIAL_FAILED_TEMPLATE.format(reason=str(exc), doc=AGENT_SANDBOX_LINUX_DOC)
    if completed.returncode == 0:
        return None
    reason = (
        _first_line(completed.stderr)
        or _first_line(completed.stdout)
        or AGENT_SANDBOX_TRIAL_EXIT_TEMPLATE.format(code=completed.returncode)
    )
    return AGENT_SANDBOX_TRIAL_FAILED_TEMPLATE.format(reason=reason, doc=AGENT_SANDBOX_LINUX_DOC)


def preflight_errors(system: str, path: str | None) -> list[str]:
    """Return one message per reason the sandbox cannot run here; empty when it can.

    Only Linux needs anything: ``bwrap`` and ``socat`` on *path*, then one trial run of ``bwrap`` that makes the user,
    process and network namespaces the sandbox is built from. The trial finds what a lookup on ``PATH`` cannot: AppArmor
    restricting unprivileged user namespaces, and a container that cannot mount ``/proc``. macOS needs nothing and runs
    nothing.

    Args:
        system: ``platform.system()``.
        path: The ``PATH`` to search; ``None`` means the process's own.
    """
    if system != PLATFORM_LINUX:
        return []
    errors: list[str] = []
    found: dict[str, str] = {}
    for tool, package in AGENT_SANDBOX_LINUX_TOOLS:
        resolved = shutil.which(tool, path=path)
        if resolved is None:
            errors.append(AGENT_SANDBOX_MISSING_TOOL_TEMPLATE.format(tool=tool, package=package))
        else:
            found[tool] = resolved
    if _BWRAP in found:
        trial = _trial_error(found[_BWRAP])
        if trial is not None:
            errors.append(trial)
    return errors
