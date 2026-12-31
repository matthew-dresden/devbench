"""The Docker proxy that agent sessions reach Docker through (spec 2 FR-17).

An agent runs in a sandbox that hides every Docker daemon socket, so it reaches Docker only through the socket of a
:class:`DockerProxy` (``DOCKER_HOST``). The proxy forwards a request to the daemon only when a row of :data:`RULES`
allows it; any other request never reaches the daemon and gets a ``403`` that says why. The rules keep an agent from
asking the daemon for what would reach the host: a bind of a hidden or unlisted path, a privileged container, a
capability or device, the host's namespaces, another session's objects, an image push, a plugin, a swarm, or a build
that fetches its context itself.

* **The rules** (:func:`evaluate`) are a pure function of a :class:`Request`, a :class:`RuleContext` and what the
  daemon says about a few objects (a :class:`SessionLookup`). Every JSON object a rule reads is matched key by key,
  exactly: the daemon decodes names in any letter case and keeps the last of a repeated key, so a key that is not
  exactly a known name and a duplicate key are refused. A field that a later Docker release adds is therefore refused
  until it is classified here.
* **The server** (:class:`DockerProxy`) reads a bounded request head, evaluates the rules, opens a fresh connection to
  the daemon for each allowed request and relays the answer as raw bytes, hijacked streams in both directions
  included. When it stops it closes every socket, joins every thread and removes the objects of the session.

Objects made through the proxy carry the label ``devbench.session=<run id>``, set by the proxy (an agent's value for
that key is overwritten, never merged). A later request about a container, exec instance, volume or network is allowed
only for an object of the session. The module imports nothing of the configuration, the CLI or the sandbox canary.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import logging
import re
import selectors
import socket
import socketserver
import threading
import urllib.parse
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any, Protocol

from devbench import agent_sandbox, constants
from devbench.push_broker import UnixHTTPConnection, bind_owner_only, prepare_socket_directory

logger = logging.getLogger(__name__)

# What an agent is told. ``{x}`` is a value the agent supplied; it is sanitized and bounded first.
_OUTSIDE_ROOTS = "bind source {x} is outside the allowed mount roots"
_NOT_ABSOLUTE = "bind source {x} is not an absolute path"
_HIDDEN_SOURCE = "bind source {x} contains or lies inside the hidden location {protected}"
_READ_ONLY_SOURCE = "bind source {x} contains {protected}, which agent sessions may not write; mount it read-only"
_NOT_SESSION_VOLUME = "volume {x} is not a session volume; create it first with docker volume create"
_VOLUME_OPTIONS = "volume driver options are not allowed"
_VOLUME_DRIVER = "volume driver {x} is not allowed"
_NETWORK_DRIVER = "network driver {x} is not allowed"
_NOT_SESSION_NETWORK = "network {x} is not a session network"
_MOUNT_TYPE = "mount type {x} is not allowed"
_PROPAGATION = "bind propagation {x} is not allowed"
_PRIVILEGED = "privileged mode is not allowed"
_CAPABILITY = "capability {x} is not allowed"
_DEVICES = "devices are not allowed"
_HOST_NETWORK = "host network is not allowed"
_NETWORK_MODE = "network mode {x} is not allowed"
_HOST_NAMESPACE = "host {x} namespace is not allowed"
_SECURITY_OPTION = "security option {x} is not allowed"
_SYSCTLS = "sysctls are not allowed"
_RUNTIME = "a non-default runtime is not allowed"
_VOLUMES_FROM = "volumes from {x} are not allowed outside the session"
_LOG_DRIVER = "log driver {x} is not allowed"
_HOST_CONFIG_FIELD = "HostConfig field {x} is not allowed"
_NOT_IN_SESSION = "{kind} {x} does not belong to this session"
_EXEC_NOT_IN_SESSION = "exec instance {x} does not belong to this session"
_IMAGE_PUSH = "image push is not allowed"
_REGISTRY_LOGIN = "registry login is not allowed"
_IMAGE_IMPORT = "importing an image from a URL is not allowed"
_REMOTE_CONTEXT = "a build context fetched by the daemon is not allowed"
_BUILD_HOST_NETWORK = "host network is not allowed in a build"
_BUILD_HOST_GATEWAY = "host-gateway extra hosts are not allowed in a build"
_UPGRADE = "connection upgrade is not allowed here"
_FRAMING = "conflicting message framing"
_FORM_TYPE = "a Content-Type that the daemon could read as a form is not allowed, as a form is read before the query"
_NOT_CANONICAL = "the path is not canonical"
_TOO_LARGE = "the request body is too large to inspect"
_NOT_JSON = "the request body is not valid JSON"
_FIELD = "field {x} is not allowed in {obj}"
_DUPLICATE = "the request body has the duplicate key {x}"
_NOT_IDENTIFIER = "{x} is not a valid identifier"
_ID_LOOKALIKE = (
    "name {x} could be read as the start of an object id; use a name with a character other than 0 to 9 and a to f"
)
_UNLISTED = "this endpoint is not allowed for agent sessions"
_HEAD_TOO_LARGE = "the request head is too large"
_HEAD_INVALID = "the request head is not valid"
_FILTERS = "the filters parameter is not valid JSON"
# The causes of a 503 other than a missing daemon, and the cleanup bound.
_DAEMON_SILENT = "the Docker daemon did not answer"
_TOO_MANY = "too many open connections to the proxy"
_PROXY_FAILED = "the proxy failed on this request"
_CLEANUP_TIMEOUT = "the removal of the session's objects did not finish within {seconds} seconds"


def _names(text: str) -> frozenset[str]:
    """Return the space-separated names in *text* (the key lists below are long)."""
    return frozenset(text.split())


_RESOURCE_KEYS = _names(
    "CpuShares Memory BlkioWeight BlkioWeightDevice BlkioDeviceReadBps BlkioDeviceWriteBps BlkioDeviceReadIOps "
    "BlkioDeviceWriteIOps CpuPeriod CpuQuota CpuRealtimePeriod CpuRealtimeRuntime CpusetCpus CpusetMems "
    "MemoryReservation MemorySwap MemorySwappiness NanoCpus OomKillDisable Init PidsLimit Ulimits CpuCount "
    "CpuPercent IOMaximumIOps IOMaximumBandwidth"
)

#: The keys each JSON object may hold, by the name a refusal gives the object. A key that is not exactly one of these
#: is refused, whatever its letter case.
OBJECT_KEYS: dict[str, frozenset[str]] = {
    "the container create body": _names(
        "Hostname Domainname User AttachStdin AttachStdout AttachStderr ExposedPorts Tty OpenStdin StdinOnce Env Cmd "
        "Healthcheck ArgsEscaped Image Volumes WorkingDir Entrypoint NetworkDisabled OnBuild Labels StopSignal "
        "StopTimeout Shell HostConfig NetworkingConfig"
    ),
    "NetworkingConfig": _names("EndpointsConfig"),
    "an endpoint object": _names(
        "IPAMConfig Links MacAddress Aliases DriverOpts GwPriority NetworkID EndpointID Gateway IPAddress IPPrefixLen "
        "IPv6Gateway GlobalIPv6Address GlobalIPv6PrefixLen DNSNames"
    ),
    "IPAMConfig": _names("IPv4Address IPv6Address LinkLocalIPs"),
    "LogConfig": _names("Type Config"),
    "RestartPolicy": _names("Name MaximumRetryCount"),
    "a mount": _names("Target Source Type ReadOnly Consistency BindOptions VolumeOptions ImageOptions TmpfsOptions"),
    "BindOptions": _names("Propagation NonRecursive CreateMountpoint ReadOnlyNonRecursive ReadOnlyForceRecursive"),
    "VolumeOptions": _names("NoCopy Labels DriverConfig Subpath"),
    "ImageOptions": _names("Subpath"),
    "TmpfsOptions": _names("SizeBytes Mode Options"),
    "the exec create body": _names(
        "AttachStdin AttachStdout AttachStderr ConsoleSize DetachKeys Tty Env Cmd Privileged User WorkingDir"
    ),
    "the exec start body": _names("Detach Tty ConsoleSize"),
    "the update body": _RESOURCE_KEYS | _names("RestartPolicy Devices DeviceCgroupRules DeviceRequests CgroupParent"),
    "the volume create body": _names("Name Driver DriverOpts Labels ClusterVolumeSpec"),
    "the network create body": _names(
        "Name Driver Scope EnableIPv4 EnableIPv6 IPAM Internal Attachable Ingress ConfigFrom ConfigOnly Options Labels"
    ),
    "the network connect body": _names("Container EndpointConfig"),
    "the network disconnect body": _names("Container Force"),
}

_MOUNT_TYPES = ("bind", "volume", "tmpfs", "image")
_LOG_DRIVERS = ("", "json-file", "local", "none")
_SECURITY_OPTIONS = ("no-new-privileges", *(f"no-new-privileges{s}{v}" for s in ":=" for v in ("true", "false")))
_SHARED_PROPAGATION = ("shared", "rshared")
_FREE_NETWORKS = ("", "default", "bridge", "none")
_CONTAINER_MODE = "container:"
#: Per namespace key: the name a refusal gives it and the values that need no check. ``container:<id>`` is allowed for
#: the process and IPC namespaces when the container is the session's.
_NAMESPACES: dict[str, tuple[str, tuple[str, ...]]] = {
    "PidMode": ("pid", ("",)),
    "IpcMode": ("ipc", ("", "private", "shareable", "none")),
    "UTSMode": ("uts", ("",)),
    "UsernsMode": ("userns", ("",)),
    "CgroupnsMode": ("cgroup", ("", "private")),
}

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}")
# Ids are 64 lower case hex digits, so only a lower case hex string of 1 to 63 digits can be the start of one.
_ID_PREFIX = re.compile(r"[0-9a-f]{1,63}")
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_VERSION_PREFIX = re.compile(r"/v\d+\.\d+(?=/|\Z)")
_ENCODED_FORBIDDEN = re.compile(r"%(?:2f|2e|00|5c)", re.IGNORECASE)
_HEADER_LINE = re.compile(r"([!#$%&'*+.^_`|~0-9A-Za-z-]+):[ \t]*(.*?)[ \t]*")
_FORM_TYPES = ("application/x-www-form-urlencoded", "multipart/")
_STATUS_101 = re.compile(rb"HTTP/1\.[01] 101[ \r]")
_CHUNK_SIZE = re.compile(rb"[0-9A-Fa-f]{1,16}")
_HOP_BY_HOP = _names(
    "connection keep-alive proxy-connection te trailer transfer-encoding upgrade content-length expect"
)


class RefusedError(Exception):
    """A request that a rule refuses; ``reason`` is the text the agent is told."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class UpstreamError(Exception):
    """The daemon could not answer a question that a rule asked, or a call of the proxy to it failed."""


def sanitize(value: object) -> str:
    """Return *value* as text that is safe in a log line and a message: control characters become ``?``, bounded."""
    return _CONTROL_CHARACTERS.sub("?", str(value))[: constants.DOCKER_PROXY_LOGGED_PATH_MAX_CHARS]


def _refuse(template: str, **values: object) -> RefusedError:
    """Return the refusal that *template* gives, every value sanitized."""
    return RefusedError(template.format(**{name: sanitize(value) for name, value in values.items()}))


@dataclass(frozen=True)
class MountPolicy:
    """Where a container started by an agent may bind from.

    Attributes:
        roots: The directories a bind source may lie in (the workspace, each checkout, the per-run temp directory and
            the mounts the operator added).
        deny_read: Hidden locations: a source that equals, contains or lies inside one is refused in every mode.
        deny_write: Locations that may be mounted read-only but not read-write.
        ignore_case: Whether paths compare without letter case (macOS).
    """

    roots: tuple[Path, ...]
    deny_read: tuple[Path, ...] = ()
    deny_write: tuple[Path, ...] = ()
    ignore_case: bool = False


class SessionLookup(Protocol):
    """What the rules ask the daemon. Both methods raise :class:`UpstreamError` when the daemon does not answer."""

    def inspect(self, kind: str, ref: str) -> Mapping[str, Any] | None:
        """The inspect document of the ``container``, ``exec``, ``volume`` or ``network`` *ref*, or ``None``."""
        ...

    def session_containers(self) -> Sequence[Mapping[str, Any]]:
        """The list summaries (they carry ``Mounts``) of every container with the session label."""
        ...


@dataclass(frozen=True)
class RuleContext:
    """What a rule needs besides the request: the session, where binds may come from and the daemon's answers."""

    session: str
    mounts: MountPolicy
    lookup: SessionLookup


@dataclass(frozen=True)
class Request:
    """One request as the rules see it: canonical path without the version prefix, query pairs, lower-case header
    names and the whole body when the rule reads one."""

    method: str
    path: str
    query: tuple[tuple[str, str], ...] = ()
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes | None = None


@dataclass(frozen=True)
class Decision:
    """What the rules say: a refusal ``reason``, or permission with what to send instead (the body with the label
    set, the query with the label filter merged) and the protocol the connection may be upgraded to."""

    reason: str | None = None
    body: bytes | None = None
    query: tuple[tuple[str, str], ...] | None = None
    upgrade: str | None = None

    @property
    def allowed(self) -> bool:
        """Whether the request may be forwarded."""
        return self.reason is None


@dataclass(frozen=True)
class Rule:
    """One row of the rule table: the methods and the whole canonical path it covers (``ref`` names the object), the
    scope (``container``, ``exec``, ``volume`` or ``network``) that object must belong to, the body check (a key of
    :data:`_BODY_CHECKS`) and the query check (a key of :data:`_CHECKS`) it applies, the protocols the connection may
    be upgraded to, and ``reason`` for a row that always refuses."""

    methods: tuple[str, ...]
    pattern: re.Pattern[str]
    scope: str = ""
    body: str = ""
    check: str = ""
    upgrades: tuple[str, ...] = ()
    reason: str | None = None


def _identifier(value: object) -> str:
    """Return *value* when it is a plain name the proxy may put into a request of its own; else refuse it."""
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise _refuse(_NOT_IDENTIFIER, x=value)
    return value


def _check_name(name: object) -> None:
    """Refuse a name that the daemon could also read as the start of an object id, because it resolves by prefix."""
    if isinstance(name, str) and _ID_PREFIX.fullmatch(name.removeprefix("/")):
        raise _refuse(_ID_LOOKALIKE, x=name)


def _object(value: object, name: str, where: str) -> dict[str, Any]:
    """Return the JSON object *value* (``None`` is an empty one); any other type refuses the field *name*."""
    if value is not None and not isinstance(value, dict):
        raise _refuse(_FIELD, x=name, obj=where)
    return value or {}


def _list(value: object, name: str, where: str) -> list[Any]:
    """Return the JSON list *value* (``None`` is an empty one); any other type refuses the field *name*."""
    if value is not None and not isinstance(value, list):
        raise _refuse(_FIELD, x=name, obj=where)
    return value or []


def _known(value: object, where: str) -> dict[str, Any]:
    """Return the object *value* after checking that every key is exactly one that *where* may hold."""
    document = _object(value, where, where)
    for key in document:
        if key not in OBJECT_KEYS[where]:
            raise _refuse(_FIELD, x=key, obj=where)
    return document


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build an object from its pairs, refusing a key that occurs twice (the daemon would keep the last)."""
    document: dict[str, Any] = {}
    for key, value in pairs:
        if key in document:
            raise _refuse(_DUPLICATE, x=key)
        document[key] = value
    return document


def _depth(text: str) -> int:
    """Return how deeply the JSON *text* nests, counting only structure outside strings."""
    depth = deepest = 0
    in_string = escaped = False
    for character in text:
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
        elif character == '"':
            in_string = True
        elif character in "[{":
            depth += 1
            deepest = max(deepest, depth)
            if deepest > constants.DOCKER_PROXY_JSON_MAX_DEPTH:
                break
        elif character in "]}":
            depth -= 1
    return deepest


def _parse_body(raw: bytes | None) -> dict[str, Any]:
    """Return the JSON object in *raw*, refusing a body that is too large, too deep, repeats a key or is no object."""
    data = raw or b""
    if len(data) > constants.DOCKER_PROXY_BODY_MAX_BYTES:
        raise RefusedError(_TOO_LARGE)
    try:
        text = data.decode("utf-8")
        if _depth(text) > constants.DOCKER_PROXY_JSON_MAX_DEPTH:
            raise RefusedError(_NOT_JSON)
        document = json.loads(text, object_pairs_hook=_no_duplicates)
    except (ValueError, RecursionError) as error:
        raise RefusedError(_NOT_JSON) from error
    if not isinstance(document, dict):
        raise RefusedError(_NOT_JSON)
    return document


def _in_session(document: Mapping[str, Any] | None, context: RuleContext, *, config: bool = False) -> bool:
    """Return whether the inspect *document* names an object that carries this session's label."""
    if document is None:
        return False
    holder = _object(document.get("Config"), "Config", "the container") if config else document
    labels = holder.get("Labels")
    return isinstance(labels, dict) and labels.get(constants.DOCKER_SESSION_LABEL) == context.session


def _session_labels(value: object, where: str, context: RuleContext) -> dict[str, Any]:
    """Return the labels in *value* with the session label set to this session, whatever it was."""
    return {**_object(value, "Labels", where), constants.DOCKER_SESSION_LABEL: context.session}


def _session_container(ref: object, context: RuleContext) -> bool:
    """Return whether *ref* is the plain name or id of an existing container of the session."""
    if not isinstance(ref, str) or _IDENTIFIER.fullmatch(ref) is None:
        return False
    return _in_session(context.lookup.inspect("container", ref), context, config=True)


def _inside(path: Path, root: Path, *, ignore_case: bool) -> bool:
    """Return whether the resolved *path* equals or lies inside *root*."""
    left, right = path, root.resolve(strict=False)
    if ignore_case:
        left, right = Path(str(left).casefold()), Path(str(right).casefold())
    return left == right or right in left.parents


def _check_bind_source(source: str, *, read_only: bool, context: RuleContext) -> None:
    """Refuse a host path that an agent may not bind: relative, hidden, outside the roots or write-protected."""
    if not source.startswith("/"):
        raise _refuse(_NOT_ABSOLUTE, x=source)
    policy = context.mounts
    resolved = Path(source).resolve(strict=False)
    for hidden in policy.deny_read:
        if agent_sandbox.overlaps(resolved, hidden, ignore_case=policy.ignore_case):
            raise _refuse(_HIDDEN_SOURCE, x=source, protected=hidden)
    if not any(_inside(resolved, root, ignore_case=policy.ignore_case) for root in policy.roots):
        raise _refuse(_OUTSIDE_ROOTS, x=source)
    for protected in () if read_only else policy.deny_write:
        if agent_sandbox.overlaps(resolved, protected, ignore_case=policy.ignore_case):
            raise _refuse(_READ_ONLY_SOURCE, x=source, protected=protected)


def _session_volume(volume: Mapping[str, Any], context: RuleContext) -> bool:
    """Return whether *volume* is the session's: it carries the label, or a session container mounts it.

    An image that declares a ``VOLUME`` makes the daemon create an unlabeled anonymous volume when the container
    starts, and ``docker compose down -v`` removes it, so a volume that a session container mounts is the session's.
    """
    if _in_session(volume, context):
        return True
    name = volume.get("Name")
    return bool(name) and any(
        isinstance(mount, dict) and mount.get("Name") == name
        for summary in context.lookup.session_containers()
        for mount in _list(summary.get("Mounts"), "Mounts", "a container summary")
    )


def _require_session_volume(name: object, context: RuleContext) -> None:
    """Refuse a named volume that is not the session's (the agent creates it first, through the proxy)."""
    volume = context.lookup.inspect("volume", _identifier(name))
    if volume is None or not _session_volume(volume, context):
        raise _refuse(_NOT_SESSION_VOLUME, x=name)


def _check_binds(key: str, value: object, context: RuleContext) -> None:
    """Check each ``src:dst[:options]`` of ``Binds``: a plain name is a volume, a path is checked as a bind source.

    An entry with no colon is an anonymous volume at that container path.
    """
    for entry in _list(value, key, "HostConfig"):
        parts = str(entry).split(":") if isinstance(entry, str) else [""]
        if len(parts) == 1 and parts[0]:
            continue
        options = parts[2].split(",") if len(parts) > 2 else []
        for option in options:
            if option in _SHARED_PROPAGATION:
                raise _refuse(_PROPAGATION, x=option)
        if _IDENTIFIER.fullmatch(parts[0]):
            _require_session_volume(parts[0], context)
        else:
            _check_bind_source(parts[0], read_only=bool({"ro", "readonly"} & set(options)), context=context)


def _check_mounts(key: str, value: object, context: RuleContext) -> None:
    """Check each ``Mounts`` entry: its keys, its type, and what the type binds from."""
    for mount in _list(value, key, "HostConfig"):
        document = _known(mount, "a mount")
        options = {name: _known(document.get(name), name) for name in OBJECT_KEYS if name.endswith("Options")}
        kind, source = document.get("Type"), document.get("Source") or ""
        if kind not in _MOUNT_TYPES:
            raise _refuse(_MOUNT_TYPE, x=kind)
        if kind == "bind":
            if (propagation := options["BindOptions"].get("Propagation")) in _SHARED_PROPAGATION:
                raise _refuse(_PROPAGATION, x=propagation)
            _check_bind_source(str(source), read_only=bool(document.get("ReadOnly")), context=context)
        elif kind == "volume":
            if options["VolumeOptions"].get("DriverConfig"):
                raise RefusedError(_VOLUME_OPTIONS)
            if source:
                _require_session_volume(source, context)


def _check_network_name(name: object, context: RuleContext) -> None:
    """Refuse a network an agent may not join: the host's, another container's, or one that is not the session's."""
    if name in _FREE_NETWORKS:
        return
    if name == "host":
        raise RefusedError(_HOST_NETWORK)
    text = str(name)
    if text.startswith(_CONTAINER_MODE):
        if not _session_container(text.removeprefix(_CONTAINER_MODE), context):
            raise _refuse(_NETWORK_MODE, x=name)
    elif _IDENTIFIER.fullmatch(text) is None or not _in_session(context.lookup.inspect("network", text), context):
        raise _refuse(_NOT_SESSION_NETWORK, x=name)


def _check_endpoint(value: object, context: RuleContext) -> None:
    """Check an endpoint object of a create or a connect: its keys, that it links nothing, and the network it names."""
    document = _known(value, "an endpoint object")
    _known(document.get("IPAMConfig"), "IPAMConfig")
    if document.get("Links"):
        raise _refuse(_FIELD, x="Links", obj="an endpoint object")
    _check_network_name(document.get("NetworkID") or "", context)


HostConfigCheck = Callable[[str, Any, RuleContext], None]


def _must_be_empty(reason: str | None = None) -> HostConfigCheck:
    """Return the check of a field that may be absent or empty but never set; *reason* is its refusal."""

    def check(key: str, value: Any, _context: RuleContext) -> None:
        if value:
            raise RefusedError(reason) if reason is not None else _refuse(_HOST_CONFIG_FIELD, x=key)

    return check


def _check_privileged(_key: str, value: Any, _context: RuleContext) -> None:
    if value:
        raise RefusedError(_PRIVILEGED)


def _check_capabilities(key: str, value: Any, _context: RuleContext) -> None:
    for capability in _list(value, key, "HostConfig"):
        if capability not in constants.DOCKER_ALLOWED_CAPABILITIES:
            raise _refuse(_CAPABILITY, x=capability)


def _check_security_options(key: str, value: Any, _context: RuleContext) -> None:
    for option in _list(value, key, "HostConfig"):
        if option not in _SECURITY_OPTIONS:
            raise _refuse(_SECURITY_OPTION, x=option)


def _check_namespace(key: str, value: Any, context: RuleContext) -> None:
    kind, free = _NAMESPACES[key]
    if value == "host":
        raise _refuse(_HOST_NAMESPACE, x=kind)
    shared = key in ("PidMode", "IpcMode") and isinstance(value, str) and value.startswith(_CONTAINER_MODE)
    if value not in free and not (shared and _session_container(value.removeprefix(_CONTAINER_MODE), context)):
        raise _refuse(_HOST_CONFIG_FIELD, x=key)


def _check_network_mode(_key: str, value: Any, context: RuleContext) -> None:
    _check_network_name(value or "", context)


def _check_volumes_from(key: str, value: Any, context: RuleContext) -> None:
    for entry in _list(value, key, "HostConfig"):
        if not _session_container(ref := str(entry).split(":")[0], context):
            raise _refuse(_VOLUMES_FROM, x=ref)


def _check_volume_driver(_key: str, value: Any, _context: RuleContext) -> None:
    if value not in ("", "local", None):
        raise _refuse(_VOLUME_DRIVER, x=value)


def _check_log_config(_key: str, value: Any, _context: RuleContext) -> None:
    if (driver := _known(value, "LogConfig").get("Type") or "") not in _LOG_DRIVERS:
        raise _refuse(_LOG_DRIVER, x=driver)


def _check_restart_policy(_key: str, value: Any, _context: RuleContext) -> None:
    _known(value, "RestartPolicy")


def _check_oom_score(key: str, value: Any, _context: RuleContext) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _refuse(_HOST_CONFIG_FIELD, x=key)


#: Every key of ``HostConfig`` in the Engine API reference, classified once. ``None`` means the value needs no check
#: (resources, ports, DNS and the like); a function checks a key that could reach the host. A key that is not here is
#: refused, so a field that a later Docker release adds stays out until someone classifies it.
HOST_CONFIG_RULES: dict[str, HostConfigCheck | None] = {
    **dict.fromkeys(_RESOURCE_KEYS),
    **dict.fromkeys(
        _names(
            "PortBindings AutoRemove ConsoleSize CapDrop Dns DnsOptions DnsSearch ExtraHosts GroupAdd PublishAllPorts "
            "ReadonlyRootfs Tmpfs ShmSize Umask"
        )
    ),
    "Binds": _check_binds,
    "Mounts": _check_mounts,
    "NetworkMode": _check_network_mode,
    "RestartPolicy": _check_restart_policy,
    "LogConfig": _check_log_config,
    "VolumeDriver": _check_volume_driver,
    "VolumesFrom": _check_volumes_from,
    "CapAdd": _check_capabilities,
    "Privileged": _check_privileged,
    "SecurityOpt": _check_security_options,
    "OomScoreAdj": _check_oom_score,
    **dict.fromkeys(_NAMESPACES, _check_namespace),
    **dict.fromkeys(("Devices", "DeviceCgroupRules", "DeviceRequests"), _must_be_empty(_DEVICES)),
    "Sysctls": _must_be_empty(_SYSCTLS),
    "Runtime": _must_be_empty(_RUNTIME),
    **dict.fromkeys(
        _names("ContainerIDFile CgroupParent Cgroup Links Isolation Annotations MaskedPaths ReadonlyPaths StorageOpt"),
        _must_be_empty(),
    ),
}


BodyCheck = Callable[[dict[str, Any], RuleContext], dict[str, Any] | None]


def _container_create(body: dict[str, Any], context: RuleContext) -> dict[str, Any] | None:
    where = "the container create body"
    _known(body, where)
    for key, setting in _object(body.get("HostConfig"), "HostConfig", where).items():
        if key not in HOST_CONFIG_RULES:
            raise _refuse(_HOST_CONFIG_FIELD, x=key)
        if (check := HOST_CONFIG_RULES[key]) is not None:
            check(key, setting, context)
    networking = _known(body.get("NetworkingConfig"), "NetworkingConfig")
    for name, endpoint in _object(networking.get("EndpointsConfig"), "EndpointsConfig", "NetworkingConfig").items():
        _check_network_name(name, context)
        _check_endpoint(endpoint, context)
    return {**body, "Labels": _session_labels(body.get("Labels"), where, context)}


def _exec_create(body: dict[str, Any], _context: RuleContext) -> dict[str, Any] | None:
    if _known(body, "the exec create body").get("Privileged"):
        raise RefusedError(_PRIVILEGED)
    return None


def _exec_start(body: dict[str, Any], _context: RuleContext) -> dict[str, Any] | None:
    _known(body, "the exec start body")
    return None


def _container_update(body: dict[str, Any], _context: RuleContext) -> dict[str, Any] | None:
    _known(body, "the update body")
    if body.get("CgroupParent"):
        raise _refuse(_FIELD, x="CgroupParent", obj="the update body")
    if any(body.get(key) for key in ("Devices", "DeviceCgroupRules", "DeviceRequests")):
        raise RefusedError(_DEVICES)
    return None


def _volume_create(body: dict[str, Any], context: RuleContext) -> dict[str, Any] | None:
    where = "the volume create body"
    _known(body, where)
    if (driver := body.get("Driver") or "") not in ("", "local"):
        raise _refuse(_VOLUME_DRIVER, x=driver)
    if body.get("DriverOpts"):
        raise RefusedError(_VOLUME_OPTIONS)
    if body.get("ClusterVolumeSpec"):
        raise _refuse(_FIELD, x="ClusterVolumeSpec", obj=where)
    return {**body, "Labels": _session_labels(body.get("Labels"), where, context)}


def _network_create(body: dict[str, Any], context: RuleContext) -> dict[str, Any] | None:
    where = "the network create body"
    _check_name(body.get("Name"))
    _known(body, where)
    if (driver := body.get("Driver") or "") not in ("", "bridge"):
        raise _refuse(_NETWORK_DRIVER, x=driver)
    return {**body, "Labels": _session_labels(body.get("Labels"), where, context)}


def _connected_container(document: dict[str, Any], context: RuleContext) -> None:
    container = document.get("Container")
    if not _session_container(_identifier(container), context):
        raise _refuse(_NOT_IN_SESSION, kind="container", x=container)


def _network_connect(body: dict[str, Any], context: RuleContext) -> dict[str, Any] | None:
    document = _known(body, "the network connect body")
    _connected_container(document, context)
    _check_endpoint(document.get("EndpointConfig"), context)
    return None


def _network_disconnect(body: dict[str, Any], context: RuleContext) -> dict[str, Any] | None:
    _connected_container(_known(body, "the network disconnect body"), context)
    return None


_BODY_CHECKS: dict[str, BodyCheck] = {
    "container_create": _container_create,
    "exec_create": _exec_create,
    "exec_start": _exec_start,
    "update": _container_update,
    "volume_create": _volume_create,
    "network_create": _network_create,
    "network_connect": _network_connect,
    "network_disconnect": _network_disconnect,
}

Query = tuple[tuple[str, str], ...]
QueryCheck = Callable[[Request, RuleContext, str], Query | None]


def _merge_filters(request: Request, context: RuleContext, _ref: str) -> Query | None:
    """Return the query with the session label added to ``filters`` (a list call or the event stream)."""
    raw = next((value for name, value in request.query if name == "filters"), "")
    try:
        parsed = json.loads(raw) if raw else {}
    except ValueError as error:
        raise RefusedError(_FILTERS) from error
    if not isinstance(parsed, dict) or not all(isinstance(value, list | dict) for value in parsed.values()):
        raise RefusedError(_FILTERS)
    merged = {
        key: list(value) if isinstance(value, list) else [name for name, enabled in value.items() if enabled]
        for key, value in parsed.items()
    }
    merged.setdefault("label", []).append(f"{constants.DOCKER_SESSION_LABEL}={context.session}")
    kept = tuple((name, value) for name, value in request.query if name != "filters")
    return (*kept, ("filters", json.dumps(merged, separators=(",", ":"))))


def _recheck_start(_request: Request, context: RuleContext, ref: str) -> Query | None:
    """Apply the bind rule again to what the daemon holds for the container: a source may have become a link."""
    if (document := context.lookup.inspect("container", ref)) is not None:
        host_config = _object(document.get("HostConfig"), "HostConfig", "the container")
        _check_binds("Binds", host_config.get("Binds"), context)
        _check_mounts("Mounts", host_config.get("Mounts"), context)
    return None


def _image_create(request: Request, _context: RuleContext, _ref: str) -> Query | None:
    if any(name == "fromSrc" for name, _ in request.query):
        raise RefusedError(_IMAGE_IMPORT)
    return None


def _check_names(request: Request, _context: RuleContext, _ref: str) -> Query | None:
    """Check every ``name`` pair of the query (Go reads the first, Python all of them); the query goes on as it came."""
    for name, value in request.query:
        if name == "name":
            _check_name(value)
    return None


def _build(request: Request, context: RuleContext, _ref: str) -> Query | None:
    for name, value in request.query:
        if name == "remote":
            raise RefusedError(_REMOTE_CONTEXT)
        if name == "networkmode":
            if value == "host":
                raise RefusedError(_BUILD_HOST_NETWORK)
            _check_network_name(value, context)
        if name == "extrahosts" and "host-gateway" in value.lower():
            raise RefusedError(_BUILD_HOST_GATEWAY)
        if name in ("securityopt", "cgroupparent") and value:
            raise _refuse(_FIELD, x=name, obj="the build query")
    return None


_CHECKS: dict[str, QueryCheck] = {
    "filters": _merge_filters,
    "start": _recheck_start,
    "image_create": _image_create,
    "build": _build,
    "name": _check_names,
}


def _check_scope(scope: str, ref: str, context: RuleContext) -> None:
    """Refuse a request about an object of another session; an object that does not exist is left to the daemon."""
    if (document := context.lookup.inspect(scope, _identifier(ref))) is None:
        return
    if scope == "exec":
        owner = context.lookup.inspect("container", _identifier(document.get("ContainerID")))
        if not _in_session(owner, context, config=True):
            raise _refuse(_EXEC_NOT_IN_SESSION, x=ref)
        return
    ours = (
        _session_volume(document, context)
        if scope == "volume"
        else _in_session(document, context, config=scope == "container")
    )
    if not ours:
        raise _refuse(_NOT_IN_SESSION, kind=scope, x=ref)


_REF = r"(?P<ref>[^/]+)"
_IMAGE = r"(?P<name>[A-Za-z0-9][A-Za-z0-9_.:@/-]*?)"


def _rule(methods: str, pattern: str, **options: Any) -> Rule:
    return Rule(tuple(methods.split(" ")), re.compile(pattern), **options)


RULES: tuple[Rule, ...] = (
    _rule("GET HEAD", r"/_ping"),
    _rule("GET", r"/version"),
    _rule("GET", r"/info"),
    _rule("GET", r"/events", check="filters"),
    _rule("GET", r"/containers/json", check="filters"),
    _rule("POST", r"/containers/create", body="container_create", check="name"),
    _rule("GET", rf"/containers/{_REF}/json", scope="container"),
    _rule("POST", rf"/containers/{_REF}/start", scope="container", check="start"),
    *(_rule("POST", rf"/containers/{_REF}/{op}", scope="container") for op in _names("stop kill restart wait resize")),
    _rule("POST", rf"/containers/{_REF}/rename", scope="container", check="name"),
    *(_rule("GET", rf"/containers/{_REF}/{op}", scope="container") for op in _names("logs top stats changes")),
    _rule("GET HEAD PUT", rf"/containers/{_REF}/archive", scope="container"),
    _rule("POST", rf"/containers/{_REF}/attach", scope="container", upgrades=("tcp",)),
    _rule("POST", rf"/containers/{_REF}/update", scope="container", body="update"),
    _rule("POST", rf"/containers/{_REF}/exec", scope="container", body="exec_create"),
    _rule("DELETE", rf"/containers/{_REF}", scope="container"),
    _rule("GET", rf"/exec/{_REF}/json", scope="exec"),
    _rule("POST", rf"/exec/{_REF}/start", scope="exec", body="exec_start", upgrades=("tcp",)),
    _rule("POST", rf"/exec/{_REF}/resize", scope="exec"),
    _rule("GET", r"/volumes", check="filters"),
    _rule("POST", r"/volumes/create", body="volume_create"),
    _rule("GET DELETE", rf"/volumes/{_REF}", scope="volume"),
    _rule("GET", r"/networks", check="filters"),
    _rule("POST", r"/networks/create", body="network_create"),
    _rule("GET DELETE", rf"/networks/{_REF}", scope="network"),
    _rule("POST", rf"/networks/{_REF}/connect", scope="network", body="network_connect"),
    _rule("POST", rf"/networks/{_REF}/disconnect", scope="network", body="network_disconnect"),
    _rule("GET", r"/images/json"),
    _rule("GET", rf"/images/{_IMAGE}/json"),
    _rule("POST", r"/images/create", check="image_create"),
    _rule("POST", rf"/images/{_IMAGE}/tag"),
    _rule("POST", rf"/images/{_IMAGE}/push", reason=_IMAGE_PUSH),
    _rule("DELETE", rf"/images/{_IMAGE}"),
    _rule("POST", r"/auth", reason=_REGISTRY_LOGIN),
    _rule("POST", r"/build", check="build"),
    _rule("POST", r"/grpc", upgrades=("h2c",)),
    _rule("POST", r"/session", upgrades=("h2c",)),
)


def canonical_path(raw: str) -> str:
    """Return the path of a request without its version prefix, or refuse a path that is not canonical.

    Raises:
        RefusedError: The path is relative or empty, holds an empty or dot segment, a NUL, a backslash, or an encoded
            slash, dot, NUL or backslash.
    """
    prefix = _VERSION_PREFIX.match(raw)
    stripped = raw[prefix.end() :] if prefix else raw
    if not stripped.startswith("/") or "\x00" in stripped or "\\" in stripped or _ENCODED_FORBIDDEN.search(stripped):
        raise RefusedError(_NOT_CANONICAL)
    if any(segment in ("", ".", "..") for segment in stripped[1:].split("/")):
        raise RefusedError(_NOT_CANONICAL)
    return stripped


def route_for(method: str, path: str) -> tuple[Rule, dict[str, str]] | None:
    """Return the first row of :data:`RULES` that covers *method* and the canonical *path*, with its named groups."""
    for rule in RULES:
        if method in rule.methods and (matched := rule.pattern.fullmatch(path)) is not None:
            return rule, matched.groupdict()
    return None


def evaluate(request: Request, context: RuleContext) -> Decision:
    """Decide whether *request* may be forwarded to the daemon, and what to change in it first.

    The function holds no state; its only side effects are the questions it asks ``context.lookup``.

    Raises:
        UpstreamError: The daemon did not answer a question (the server answers the request with a 503).
    """
    try:
        routed = route_for(request.method, request.path)
        if routed is None:
            raise RefusedError(_UNLISTED)
        rule, groups = routed
        if rule.reason is not None:
            raise RefusedError(rule.reason)
        upgrade = request.headers.get("upgrade", "").lower() or None
        if upgrade is not None and upgrade not in rule.upgrades:
            raise RefusedError(_UPGRADE)
        if rule.scope:
            _check_scope(rule.scope, groups["ref"], context)
        body = None
        if rule.body and (rewritten := _BODY_CHECKS[rule.body](_parse_body(request.body), context)) is not None:
            body = json.dumps(rewritten, separators=(",", ":")).encode("utf-8")
        query = _CHECKS[rule.check](request, context, groups.get("ref", "")) if rule.check else None
    except RefusedError as refusal:
        return Decision(reason=refusal.reason)
    return Decision(body=body, query=query, upgrade=upgrade)


_INSPECT_PATHS = {
    "container": "/containers/{}/json",
    "exec": "/exec/{}/json",
    "volume": "/volumes/{}",
    "network": "/networks/{}",
}


class DaemonClient:
    """The proxy's own client of the Docker daemon: inspects for the rules, lists and removals for the cleanup.

    Implements :class:`SessionLookup`. Every call opens a connection of its own, so the client holds no state and is
    safe to share between threads. With no socket every call raises :class:`UpstreamError`.
    """

    def __init__(self, socket_file: Path | None, session: str) -> None:
        self._socket = socket_file
        self._session = session

    def call(self, method: str, path: str, *, timeout: float | None = None) -> tuple[int, Any]:
        """Return the status and the decoded JSON body (``None`` when empty) of a request to the daemon.

        Raises:
            UpstreamError: The daemon cannot be reached or answers something that is not JSON.
        """
        if self._socket is None:
            raise UpstreamError(_DAEMON_SILENT)
        connection = UnixHTTPConnection(
            str(self._socket), timeout=constants.DOCKER_PROXY_UPSTREAM_TIMEOUT_SECONDS if timeout is None else timeout
        )
        try:
            connection.request(method, path)
            response = connection.getresponse()
            data = response.read()
            payload = json.loads(data) if data else None
        except (OSError, http.client.HTTPException, ValueError) as error:
            raise UpstreamError(_DAEMON_SILENT) from error
        finally:
            connection.close()
        return response.status, payload

    def inspect(self, kind: str, ref: str) -> Mapping[str, Any] | None:
        status, payload = self.call("GET", _INSPECT_PATHS[kind].format(urllib.parse.quote(ref, safe="")))
        if status == http.HTTPStatus.NOT_FOUND:
            return None
        if status != http.HTTPStatus.OK or not isinstance(payload, dict):
            raise UpstreamError(_DAEMON_SILENT)
        return payload

    def listing(self, path: str, *, timeout: float | None = None, **parameters: str) -> Any:
        """Return what GET *path* lists for the session label (and *parameters*)."""
        label = json.dumps({"label": [f"{constants.DOCKER_SESSION_LABEL}={self._session}"]})
        status, payload = self.call(
            "GET", f"{path}?{urllib.parse.urlencode({**parameters, 'filters': label})}", timeout=timeout
        )
        if status != http.HTTPStatus.OK:
            raise UpstreamError(_DAEMON_SILENT)
        return payload

    def session_containers(self) -> Sequence[Mapping[str, Any]]:
        payload = self.listing("/containers/json", all="1")
        if not isinstance(payload, list):
            raise UpstreamError(_DAEMON_SILENT)
        return payload

    def remove_session_objects(self, *, timeout: float) -> tuple[int, int, int]:
        """Remove every container (forced, with its volumes), then network, then volume of the session.

        Returns:
            How many containers, networks and volumes were removed.

        Raises:
            UpstreamError: The daemon failed a call; nothing after it is attempted.
        """
        containers = [item["Id"] for item in self.listing("/containers/json", timeout=timeout, all="1") or []]
        networks = [item["Id"] for item in self.listing("/networks", timeout=timeout) or []]
        volumes = [item["Name"] for item in (self.listing("/volumes", timeout=timeout) or {}).get("Volumes") or []]
        for kind, idents, suffix in (
            ("containers", containers, "?force=1&v=1"),
            ("networks", networks, ""),
            ("volumes", volumes, ""),
        ):
            for ident in idents:
                status, _ = self.call(
                    "DELETE", f"/{kind}/{urllib.parse.quote(ident, safe='')}{suffix}", timeout=timeout
                )
                if status >= http.HTTPStatus.BAD_REQUEST and status != http.HTTPStatus.NOT_FOUND:
                    raise UpstreamError(_DAEMON_SILENT)
        return len(containers), len(networks), len(volumes)


class _BadHeadError(Exception):
    """A request head the bounded parser will not accept; ``reason`` says why."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Reader:
    """A buffered reader over a socket: the bounded head and the body that follows it."""

    def __init__(self, source: socket.socket) -> None:
        self._source = source
        self.buffer = b""

    def _fill(self) -> bool:
        data = self._source.recv(constants.DOCKER_PROXY_RELAY_CHUNK_BYTES)
        self.buffer += data
        return bool(data)

    def read_until(self, marker: bytes, limit: int) -> bytes | None:
        """Return the bytes up to and including *marker*, or ``None`` when the peer closed with nothing sent."""
        while (index := self.buffer.find(marker)) < 0:
            if len(self.buffer) > limit:
                raise _BadHeadError(_HEAD_TOO_LARGE)
            if not self._fill():
                if self.buffer:
                    raise _BadHeadError(_HEAD_INVALID)
                return None
        if (end := index + len(marker)) > limit:
            raise _BadHeadError(_HEAD_TOO_LARGE)
        data, self.buffer = self.buffer[:end], self.buffer[end:]
        return data

    def read_exact(self, size: int) -> bytes:
        """Return exactly *size* bytes; a peer that closes early is a bad request."""
        while len(self.buffer) < size:
            if not self._fill():
                raise _BadHeadError(_HEAD_INVALID)
        data, self.buffer = self.buffer[:size], self.buffer[size:]
        return data


@dataclass(frozen=True)
class _Head:
    method: str
    target: str
    headers: tuple[tuple[str, str], ...]

    @property
    def raw_path(self) -> str:
        return self.target.partition("?")[0]

    @property
    def raw_query(self) -> str:
        return self.target.partition("?")[2]

    def first(self, name: str) -> str | None:
        return next((value for key, value in self.headers if key.lower() == name), None)


def _parse_head(raw: bytes) -> _Head:
    """Parse a request head into its method, target and headers, refusing anything the proxy will not relay."""
    lines = raw[:-4].decode("latin-1").split("\r\n")
    if len(lines) - 1 > constants.DOCKER_PROXY_HEADERS_MAX:
        raise _BadHeadError(_HEAD_TOO_LARGE)
    method, _, rest = lines[0].partition(" ")
    target, _, version = rest.partition(" ")
    if not method.isalpha() or not target.startswith("/") or version not in ("HTTP/1.1", "HTTP/1.0"):
        raise _BadHeadError(_HEAD_INVALID)
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        matched = _HEADER_LINE.fullmatch(line)
        if matched is None or _CONTROL_CHARACTERS.search(matched.group(2).replace("\t", " ")):
            raise _BadHeadError(_HEAD_INVALID)
        headers.append((matched.group(1), matched.group(2)))
    return _Head(method.upper(), target, tuple(headers))


def _check_content_type(head: _Head) -> None:
    """Refuse a request that the daemon could read as a form: it takes a form's values before the query's."""
    for name, value in head.headers:
        if name.lower() == "content-type" and (not value.isascii() or value.lower().startswith(_FORM_TYPES)):
            raise RefusedError(_FORM_TYPE)


def _framing(head: _Head) -> tuple[int, bool]:
    """Return the body length and whether it is chunked; refuse framing that two parsers could read differently."""
    lengths = [value for name, value in head.headers if name.lower() == "content-length"]
    encodings = [value for name, value in head.headers if name.lower() == "transfer-encoding"]
    if len(lengths) + len(encodings) > 1 or (encodings and encodings[0].lower() != "chunked"):
        raise RefusedError(_FRAMING)
    if lengths:
        if not (lengths[0].isascii() and lengths[0].isdigit()):
            raise RefusedError(_FRAMING)
        return int(lengths[0]), False
    return 0, bool(encodings)


def _chunks(reader: _Reader) -> Iterator[tuple[bytes, bytes]]:
    """Yield ``(raw, payload)`` pieces of a chunked body: the framing exactly as it came and the data in it, at most one
    relay chunk of data at a time, so a huge chunk is never held whole. The last piece carries the trailer."""
    limit = constants.DOCKER_PROXY_HEAD_MAX_BYTES
    while True:
        line = reader.read_until(b"\r\n", limit) or b""
        token = line.split(b";")[0].rstrip(b" \t\r\n")
        if _CHUNK_SIZE.fullmatch(token) is None:
            raise _BadHeadError(_HEAD_INVALID)
        if size := int(token, 16):
            yield line, b""
            while size:
                piece = reader.read_exact(min(size, constants.DOCKER_PROXY_RELAY_CHUNK_BYTES))
                size -= len(piece)
                yield piece, piece
            if (end := reader.read_exact(2)) != b"\r\n":
                raise _BadHeadError(_HEAD_INVALID)
            yield end, b""
            continue
        trailer = line
        for _ in range(constants.DOCKER_PROXY_HEADERS_MAX + 1):
            trailer += (text := reader.read_until(b"\r\n", limit) or b"\r\n")
            if text == b"\r\n":
                yield trailer, b""
                return
        raise _BadHeadError(_HEAD_TOO_LARGE)


def _json_response(status: http.HTTPStatus, message: str) -> bytes:
    """Return a complete response that carries ``{"message": message}``, the form the Docker client prints."""
    body = json.dumps({"message": message}).encode("utf-8")
    head = (
        f"HTTP/1.1 {status.value} {status.phrase}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    )
    return head.encode("ascii") + body


def _copy(source: socket.socket, sink: socket.socket) -> None:
    """Copy *source* to *sink* until it ends or fails, then end the sink's writing side (half-close)."""
    try:
        while data := source.recv(constants.DOCKER_PROXY_RELAY_CHUNK_BYTES):
            sink.sendall(data)
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            sink.shutdown(socket.SHUT_WR)


class _Exchange:
    """One client connection: one request, its rule decision, and the relay of the daemon's answer."""

    def __init__(self, proxy: DockerProxy, client: socket.socket) -> None:
        self._proxy = proxy
        self._client = client
        self._reader = _Reader(client)
        self._method = self._path = "-"
        self._unread = 0

    def run(self) -> None:
        """Serve the one request of the connection; nothing escapes (a client that went away ends it quietly)."""
        try:
            self._client.settimeout(constants.DOCKER_PROXY_UPSTREAM_TIMEOUT_SECONDS)
            self._serve()
        except UpstreamError as error:
            self._unavailable(str(error))
        except (OSError, _BadHeadError):
            return
        except Exception:
            logger.exception("the Docker proxy failed on a request")
            self._unavailable(_PROXY_FAILED)

    def _unavailable(self, reason: str) -> None:
        """Log and answer with the 503 for a daemon that did not answer this request."""
        logger.warning(constants.DOCKER_UNAVAILABLE_LOG_FORMAT, sanitize(reason))
        text = constants.DOCKER_UNAVAILABLE_TEMPLATE.format(tag=constants.DOCKER_UNAVAILABLE_TAG, reason=reason)
        self._answer(http.HTTPStatus.SERVICE_UNAVAILABLE, text)

    def _answer(self, status: http.HTTPStatus, message: str) -> None:
        """Send a complete JSON answer, after reading what a small body leaves so the client sees no reset."""
        with contextlib.suppress(OSError, _BadHeadError):
            self._reader.read_exact(min(self._unread, constants.DOCKER_PROXY_REFUSAL_DRAIN_BYTES))
        with contextlib.suppress(OSError):
            self._client.sendall(_json_response(status, message))

    def _refuse(self, reason: str, status: http.HTTPStatus = http.HTTPStatus.FORBIDDEN) -> None:
        """Log the refusal line at WARNING and send it as the body of the answer."""
        line = constants.DOCKER_REFUSED_LINE_TEMPLATE.format(
            method=sanitize(self._method), path=sanitize(self._path), reason=reason
        )
        logger.warning("%s", line)
        self._answer(status, line)

    def _serve(self) -> None:
        try:
            raw = self._reader.read_until(b"\r\n\r\n", constants.DOCKER_PROXY_HEAD_MAX_BYTES)
            if raw is None:
                return
            head = _parse_head(raw)
        except _BadHeadError as bad:
            self._refuse(bad.reason, http.HTTPStatus.BAD_REQUEST)
            return
        self._method, self._path = head.method, head.raw_path
        try:
            length, chunked = _framing(head)
            self._unread = length
            _check_content_type(head)
            if (disabled := self._proxy.unavailable) is not None:
                self._answer(http.HTTPStatus.SERVICE_UNAVAILABLE, disabled)
                return
            path = canonical_path(head.raw_path)
            routed = route_for(head.method, path)
            body = self._read_body(length, chunked) if routed is not None and routed[0].body else None
        except RefusedError as refusal:
            self._refuse(refusal.reason)
            return
        except _BadHeadError as bad:
            self._refuse(bad.reason, http.HTTPStatus.BAD_REQUEST)
            return
        request = Request(
            method=head.method,
            path=path,
            query=tuple(urllib.parse.parse_qsl(head.raw_query, keep_blank_values=True)),
            headers={name.lower(): value for name, value in reversed(head.headers)},
            body=body,
        )
        decision = evaluate(request, self._proxy.context)
        if decision.reason is not None:
            self._refuse(decision.reason)
            return
        self._forward(head, decision, body, length, chunked)

    def _read_body(self, length: int, chunked: bool) -> bytes:
        """Read the whole body of a request whose rule inspects it, refusing one over the limit."""
        limit = constants.DOCKER_PROXY_BODY_MAX_BYTES
        if not chunked:
            if length > limit:
                raise RefusedError(_TOO_LARGE)
            self._unread = 0
            return self._reader.read_exact(length)
        collected = b""
        for _, payload in _chunks(self._reader):
            collected += payload
            if len(collected) > limit:
                raise RefusedError(_TOO_LARGE)
        self._unread = 0
        return collected

    @staticmethod
    def _upstream_head(head: _Head, decision: Decision, body: bytes | None, length: int, chunked: bool) -> bytes:
        query = head.raw_query if decision.query is None else urllib.parse.urlencode(decision.query)
        lines = [f"{head.method} {head.raw_path}{'?' + query if query else ''} HTTP/1.1"]
        lines += [f"{name}: {value}" for name, value in head.headers if name.lower() not in _HOP_BY_HOP]
        lines += ["Host: docker"] if head.first("host") is None else []
        if body is not None:
            lines.append(f"Content-Length: {len(body)}")
        elif chunked:
            lines.append("Transfer-Encoding: chunked")
        elif length:
            lines.append(f"Content-Length: {length}")
        lines.append(f"Connection: Upgrade\r\nUpgrade: {decision.upgrade}" if decision.upgrade else "Connection: close")
        return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")

    def _forward(self, head: _Head, decision: Decision, body: bytes | None, length: int, chunked: bool) -> None:
        """Send the request to the daemon on a connection of its own and relay what comes back."""
        sent = decision.body if decision.body is not None else body
        upstream = self._proxy.connect_upstream()
        try:
            upstream.sendall(self._upstream_head(head, decision, sent, length, chunked))
            if sent is not None:
                upstream.sendall(sent)
            elif chunked:
                for raw, _ in _chunks(self._reader):
                    upstream.sendall(raw)
            elif length:
                self._relay_body(upstream, length)
            self._relay_response(upstream)
        finally:
            self._proxy.release(upstream)

    def _relay_body(self, upstream: socket.socket, length: int) -> None:
        """Copy *length* bytes of body from the client to the daemon without reading them."""
        while length:
            chunk = self._reader.read_exact(min(length, constants.DOCKER_PROXY_RELAY_CHUNK_BYTES))
            upstream.sendall(chunk)
            length -= len(chunk)

    def _relay_response(self, upstream: socket.socket) -> None:
        """Relay the daemon's answer as raw bytes: until it closes, or in both directions after a ``101``."""
        idle = constants.DOCKER_PROXY_IDLE_TIMEOUT_SECONDS
        self._client.settimeout(idle)
        upstream.settimeout(idle)
        if not (first := upstream.recv(constants.DOCKER_PROXY_RELAY_CHUNK_BYTES)):
            raise UpstreamError(_DAEMON_SILENT)
        self._client.sendall(first)
        if _STATUS_101.match(first):
            self._pump_both(upstream)
            return
        with selectors.DefaultSelector() as selector:
            selector.register(upstream, selectors.EVENT_READ)
            selector.register(self._client, selectors.EVENT_READ)
            while events := selector.select(idle):
                for key, _ in events:
                    sock = key.fileobj
                    if not (data := sock.recv(constants.DOCKER_PROXY_RELAY_CHUNK_BYTES)):  # type: ignore[union-attr]
                        return
                    if sock is upstream:
                        self._client.sendall(data)

    def _pump_both(self, upstream: socket.socket) -> None:
        """Copy a hijacked stream both ways, passing each side's half-close on to the other."""
        outbound = threading.Thread(
            target=_copy, args=(self._client, upstream), name=f"{constants.DOCKER_PROXY_THREAD_NAME}-relay", daemon=True
        )
        outbound.start()
        _copy(upstream, self._client)
        for sock in (upstream, self._client):
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
        outbound.join()


def _run_exchange(request: socket.socket, _client_address: Any, server: _Server) -> None:
    _Exchange(server.proxy, request).run()


class _Server(socketserver.UnixStreamServer):
    """The listening side: a thread and a socket for each client, all of which ``close_connections`` ends."""

    daemon_threads = True
    request_queue_size = constants.DOCKER_PROXY_MAX_CONNECTIONS

    def __init__(self, socket_file: str, proxy: DockerProxy) -> None:
        self.proxy = proxy
        self._lock = threading.Lock()
        self._clients: set[socket.socket] = set()
        self._upstreams: set[socket.socket] = set()
        self._threads: set[threading.Thread] = set()
        super().__init__(socket_file, _run_exchange)  # type: ignore[arg-type]

    def track_upstream(self, sock: socket.socket) -> None:
        with self._lock:
            self._upstreams.add(sock)

    def release(self, sock: socket.socket) -> None:
        with self._lock:
            self._clients.discard(sock)
            self._upstreams.discard(sock)
        sock.close()

    def process_request(self, request: Any, client_address: Any) -> None:
        with self._lock:
            full = len(self._clients) >= constants.DOCKER_PROXY_MAX_CONNECTIONS
            if not full:
                self._clients.add(request)
        if full:
            logger.warning(constants.DOCKER_UNAVAILABLE_LOG_FORMAT, _TOO_MANY)
            with contextlib.suppress(OSError):
                request.settimeout(constants.DOCKER_PROXY_UPSTREAM_TIMEOUT_SECONDS)
                text = constants.DOCKER_UNAVAILABLE_TEMPLATE.format(
                    tag=constants.DOCKER_UNAVAILABLE_TAG, reason=_TOO_MANY
                )
                request.sendall(_json_response(http.HTTPStatus.SERVICE_UNAVAILABLE, text))
            self.shutdown_request(request)
            return
        thread = threading.Thread(
            target=self._serve,
            args=(request, client_address),
            name=f"{constants.DOCKER_PROXY_THREAD_NAME}-connection",
            daemon=True,
        )
        with self._lock:
            self._threads.add(thread)
        thread.start()

    def _serve(self, request: socket.socket, client_address: Any) -> None:
        try:
            self.finish_request(request, client_address)
        finally:
            self.release(request)
            with self._lock:
                self._threads.discard(threading.current_thread())

    def close_connections(self) -> None:
        """Close every socket still open, so that each thread of a client ends, then join them."""
        with self._lock:
            sockets, threads = [*self._clients, *self._upstreams], list(self._threads)
        for sock in sockets:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()
        for thread in threads:
            thread.join(constants.DOCKER_PROXY_UPSTREAM_TIMEOUT_SECONDS)


class DockerProxy:
    """The Docker proxy of one ``devbench start`` run, on a Unix socket in the run directory.

    A context manager: ``with DockerProxy(...) as proxy: ...`` binds the socket and serves, and on exit stops, closes
    every socket and thread it made and removes the session's objects from the daemon.

    Args:
        socket_file: Where the proxy listens.
        session: The run id; every object made through the proxy carries it as ``devbench.session``.
        mounts: Where a container started through the proxy may bind from.
        upstream: The daemon's socket, or ``None`` when no daemon answered (then every request gets a 503).
        no_daemon_reason: The sentence for that 503, without its period.
    """

    def __init__(
        self, socket_file: Path, *, session: str, mounts: MountPolicy, upstream: Path | None, no_daemon_reason: str = ""
    ) -> None:
        self.socket = socket_file
        self.session = session
        self.upstream = upstream
        self._no_daemon_reason = no_daemon_reason
        self._unavailable: str | None = None
        if upstream is None:
            self._unavailable = constants.DOCKER_UNAVAILABLE_TEMPLATE.format(
                tag=constants.DOCKER_UNAVAILABLE_TAG, reason=no_daemon_reason
            )
        self.client = DaemonClient(upstream, session)
        self.context = RuleContext(session=session, mounts=mounts, lookup=self.client)
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None

    @property
    def unavailable(self) -> str | None:
        """The text every request is answered with (a 503) while Docker is off for agents; ``None`` while it is on."""
        return self._unavailable

    def disable(self, message: str) -> None:
        """Answer every later request with a 503 carrying *message* (the startup probe failed)."""
        self._unavailable = message

    def __enter__(self) -> DockerProxy:
        self.start()
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        self.stop()

    def start(self) -> None:
        """Bind the socket owner-only and serve; the socket is bound before this returns, so a client can connect.

        Raises:
            RuntimeError: Already started, or the socket cannot be bound (the message names the setting to change).
        """
        if self._server is not None:
            raise RuntimeError("the Docker proxy is already started")
        prepare_socket_directory(self.socket, "Docker proxy")
        server = bind_owner_only(self.socket, "Docker proxy", lambda path: _Server(path, self))
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": constants.BROKER_STOP_POLL_SECONDS},
            name=constants.DOCKER_PROXY_THREAD_NAME,
            daemon=True,
        )
        self._thread.start()
        if self.upstream is None:
            logger.warning(constants.DOCKER_UNAVAILABLE_LOG_FORMAT, sanitize(self._no_daemon_reason))

    def stop(self) -> None:
        """Stop serving, close every socket, join every thread, remove the socket file and the session's objects.

        Safe to call more than once; never raises. The removal goes through the daemon's own socket, bounded by
        ``DOCKER_PROXY_CLEANUP_TIMEOUT_SECONDS`` and not attempted when there is no daemon or Docker is off.
        """
        server, thread = self._server, self._thread
        if server is None or thread is None:
            return
        self._server = self._thread = None
        server.shutdown()
        server.server_close()
        thread.join()
        server.close_connections()
        self.socket.unlink(missing_ok=True)
        self._remove_session_objects()

    def connect_upstream(self) -> socket.socket:
        """Return a new connection to the daemon, tracked so that ``stop`` closes it.

        Raises:
            UpstreamError: There is no daemon or it does not accept the connection.
        """
        if self.upstream is None or self._server is None:
            raise UpstreamError(_DAEMON_SILENT)
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(constants.DOCKER_PROXY_UPSTREAM_TIMEOUT_SECONDS)
        try:
            connection.connect(str(self.upstream))
        except OSError as error:
            connection.close()
            raise UpstreamError(_DAEMON_SILENT) from error
        self._server.track_upstream(connection)
        return connection

    def release(self, connection: socket.socket) -> None:
        """Close a connection made by :meth:`connect_upstream`."""
        if self._server is not None:
            self._server.release(connection)
        else:
            connection.close()

    def _remove_session_objects(self) -> None:
        if self.upstream is None or self._unavailable is not None:
            return
        outcome: list[tuple[int, int, int] | Exception] = []
        bound = constants.DOCKER_PROXY_CLEANUP_TIMEOUT_SECONDS

        def work() -> None:
            try:
                outcome.append(self.client.remove_session_objects(timeout=bound))
            except Exception as error:
                outcome.append(error)

        worker = threading.Thread(target=work, name=f"{constants.DOCKER_PROXY_THREAD_NAME}-cleanup", daemon=True)
        worker.start()
        worker.join(bound)
        if worker.is_alive():
            logger.warning(constants.DOCKER_CLEANUP_FAILED_LOG_FORMAT, _CLEANUP_TIMEOUT.format(seconds=bound))
        elif isinstance(result := outcome[0], Exception):
            logger.warning(constants.DOCKER_CLEANUP_FAILED_LOG_FORMAT, sanitize(result))
        else:
            logger.info(constants.DOCKER_SESSION_CLEANED_LOG_FORMAT, *result)
