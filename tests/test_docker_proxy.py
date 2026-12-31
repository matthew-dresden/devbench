"""Tests for the Docker proxy that agent sessions reach Docker through (spec 2 FR-17).

The rule table is tested as pure functions (:func:`devbench.docker_proxy.evaluate` with a scripted lookup); the server
is tested against an in-process stand-in for the Docker daemon: a threaded HTTP server on a Unix socket in the private
state directory of the test, below the temp directory. No test reaches a real daemon socket, starts a process or waits
for real time; every bound of the product is a constant that a test patches to a small value.

``RECORDED_SESSION`` holds what a real Docker client and Compose sent through the proxy to a real daemon: a pull by
digest, ``compose up`` and ``down -v`` of two services and ``docker run -v /data``. The one thing a capture could not
record, and that these tests script from the API reference instead, is a bind of a checkout, its check when the
container starts, and the BuildKit transport (its ``/grpc`` and ``/session`` traffic is gRPC, not JSON).
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import socket as socket_module
import stat
import threading
import urllib.parse
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any, ClassVar

import pytest
from test_integration.conftest import isolated_state_home

from devbench import constants as constants_module
from devbench import docker_proxy
from devbench.constants import (
    DOCKER_ALLOWED_CAPABILITIES,
    DOCKER_PROXY_BODY_MAX_BYTES,
    DOCKER_PROXY_LOGGED_PATH_MAX_CHARS,
    DOCKER_SESSION_LABEL,
)
from devbench.docker_proxy import (
    HOST_CONFIG_RULES,
    RULES,
    DaemonClient,
    Decision,
    DockerProxy,
    MountPolicy,
    RefusedError,
    Request,
    RuleContext,
    UpstreamError,
    canonical_path,
    evaluate,
    route_for,
    sanitize,
)

SESSION = "abc123def456"
OTHER_SESSION = "ffff00001111"
LABEL = DOCKER_SESSION_LABEL


@pytest.mark.unit
class TestCanonicalPath:
    """Only a canonical path is routed; the version prefix is the one thing removed from it."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("/_ping", "/_ping"),
            ("/v1.24/containers/json", "/containers/json"),
            ("/v1.57/containers/create", "/containers/create"),
            ("/v1.57/_ping", "/_ping"),
            ("/v12.7/info", "/info"),
            ("/containers/ab12/json", "/containers/ab12/json"),
            (
                "/v1.57/images/public.ecr.aws/docker/library/busybox@sha256:0/json",
                "/images/public.ecr.aws/docker/library/busybox@sha256:0/json",
            ),
        ],
    )
    def test_a_canonical_path_loses_only_its_version_prefix(self, raw: str, expected: str) -> None:
        assert canonical_path(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "containers/json",
            "//containers/json",
            "/containers//json",
            "/containers/./json",
            "/containers/../json",
            "/containers/json/",
            "/containers/%2e%2e/json",
            "/containers/%2E/json",
            "/containers%2fjson",
            "/containers%2Fjson",
            "/containers/a%00b/json",
            "/containers/a\x00b/json",
            "/containers/a\\b/json",
            "/containers/a%5cb/json",
            "/containers/a%5Cb/json",
            "/v1.57",
            "/v1.57/",
            "/v1.57//containers/json",
            "/v1.57/../containers/json",
        ],
    )
    def test_any_other_form_of_the_path_is_refused_as_not_canonical(self, raw: str) -> None:
        with pytest.raises(RefusedError) as raised:
            canonical_path(raw)

        assert raised.value.reason == "the path is not canonical"


@pytest.mark.unit
class TestSanitize:
    """One sanitizer for every value an agent supplies before it reaches a log line or a message."""

    def test_control_characters_become_question_marks(self) -> None:
        assert sanitize("a\nb\r\x1b[31mc\x00d\x7fe") == "a?b??[31mc?d?e"

    def test_a_value_is_cut_at_the_bound_of_the_constant(self) -> None:
        assert sanitize("x" * (DOCKER_PROXY_LOGGED_PATH_MAX_CHARS + 50)) == "x" * DOCKER_PROXY_LOGGED_PATH_MAX_CHARS

    def test_a_value_of_exactly_the_bound_is_kept_whole(self) -> None:
        assert sanitize("y" * DOCKER_PROXY_LOGGED_PATH_MAX_CHARS) == "y" * DOCKER_PROXY_LOGGED_PATH_MAX_CHARS

    def test_a_non_string_is_shown_by_its_text(self) -> None:
        assert sanitize(["a", 1]) == "['a', 1]"

    def test_the_two_unicode_line_separators_become_question_marks_too(self) -> None:
        assert sanitize("a\u2028b\u2029c") == "a?b?c"

    def test_a_refusal_that_repeats_a_value_with_a_line_separator_shows_a_question_mark(self, world: World) -> None:
        refused(world.host_config(Binds=["/etc\u2028x:/w"]), "bind source /etc?x is outside the allowed mount roots")


class FakeLookup:
    """A scripted :class:`SessionLookup`: inspect documents by ``(kind, ref)``, every question recorded."""

    def __init__(self) -> None:
        self.documents: dict[tuple[str, str], dict[str, Any]] = {}
        self.summaries: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str]] = []
        self.down = False

    def add(self, kind: str, ref: str, document: dict[str, Any]) -> None:
        self.documents[(kind, ref)] = document

    def inspect(self, kind: str, ref: str) -> dict[str, Any] | None:
        self.calls.append((kind, ref))
        if self.down:
            raise UpstreamError("the Docker daemon did not answer")
        return self.documents.get((kind, ref))

    def session_containers(self) -> list[dict[str, Any]]:
        self.calls.append(("session_containers", ""))
        if self.down:
            raise UpstreamError("the Docker daemon did not answer")
        return self.summaries


def container_document(session: str | None = SESSION, **host_config: Any) -> dict[str, Any]:
    """The inspect document of a container: its label (none when *session* is ``None``) and its ``HostConfig``."""
    return {"Config": {"Labels": {} if session is None else {LABEL: session}}, "HostConfig": host_config}


def labelled(session: str | None = SESSION, **fields: Any) -> dict[str, Any]:
    """The inspect document of a volume or a network."""
    return {"Labels": {} if session is None else {LABEL: session}, **fields}


@dataclass
class World:
    """A workspace, a checkout and the hidden places around them, with a lookup that knows a few objects."""

    home: Path
    workspace: Path
    checkout: Path
    run_tmp: Path
    fixtures: Path
    socket: Path
    lookup: FakeLookup

    @property
    def policy(self) -> MountPolicy:
        return MountPolicy(
            roots=(self.workspace, self.checkout, self.run_tmp, self.fixtures),
            deny_read=(self.home / ".aws", self.home / ".config" / "gh", self.home / ".ssh", self.socket),
            deny_write=(self.workspace / "backlog" / "config",),
        )

    @property
    def context(self) -> RuleContext:
        return RuleContext(session=SESSION, mounts=self.policy, lookup=self.lookup)

    def decide(
        self,
        method: str,
        path: str,
        body: object = None,
        *,
        query: Sequence[tuple[str, str]] = (),
        headers: Mapping[str, str] | None = None,
    ) -> Decision:
        raw = body if body is None or isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        return evaluate(Request(method, path, tuple(query), dict(headers or {}), raw), self.context)

    def create(self, **body: Any) -> Decision:
        return self.decide("POST", "/containers/create", {"Image": "busybox", **body})

    def host_config(self, **host_config: Any) -> Decision:
        return self.create(HostConfig=host_config)


@pytest.fixture
def world(tmp_path: Path) -> World:
    """The places an agent could bind from, a lookup with a session container, volume and network, and foreign ones."""
    home = tmp_path / "home"
    workspace, checkout = home / "work" / "ws", home / "work" / "co"
    run_tmp, fixtures = tmp_path / "run" / "tmp", tmp_path / "opt" / "fixtures"
    for directory in (workspace / "src", workspace / "backlog" / "config", checkout, run_tmp, fixtures):
        directory.mkdir(parents=True)
    for hidden in (home / ".aws", home / ".config" / "gh", home / ".ssh"):
        hidden.mkdir(parents=True)
    (checkout / "escape").symlink_to(home, target_is_directory=True)
    (tmp_path / "elsewhere").mkdir()
    (checkout / "away").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    lookup = FakeLookup()
    lookup.add("container", "c1", container_document())
    lookup.add("container", "other", container_document(OTHER_SESSION))
    lookup.add("container", "plain", container_document(None))
    lookup.add("container", "escaper", container_document(Binds=[f"{checkout / 'escape'}:/w"]))
    lookup.add("volume", "v1", labelled(Name="v1"))
    lookup.add("volume", "vx", labelled(OTHER_SESSION, Name="vx"))
    lookup.add("volume", "vm", labelled(None, Name="vm"))
    lookup.add("network", "n1", labelled())
    lookup.add("network", "nx", labelled(OTHER_SESSION))
    lookup.add("exec", "e1", {"ContainerID": "c1"})
    lookup.add("exec", "e2", {"ContainerID": "other"})
    lookup.summaries = [{"Id": "c1", "Mounts": [{"Type": "volume", "Name": "vm"}, {"Type": "bind", "Source": "/x"}]}]
    return World(home, workspace, checkout, run_tmp, fixtures, tmp_path / "var" / "daemon.sock", lookup)


def refused(decision: Decision, reason: str) -> None:
    assert decision.reason == reason
    assert not decision.allowed


def allowed(decision: Decision) -> Decision:
    assert decision.reason is None, decision.reason
    assert decision.allowed
    return decision


#: Every endpoint of the Engine API reference for version 1.57 (``{x}`` is an object), one entry each.
ENGINE_ENDPOINTS = """
GET /containers/json; POST /containers/create; GET /containers/{id}/json; GET /containers/{id}/top;
GET /containers/{id}/logs; GET /containers/{id}/changes; GET /containers/{id}/export;
GET /containers/{id}/stats; POST /containers/{id}/resize; POST /containers/{id}/start;
POST /containers/{id}/stop; POST /containers/{id}/restart; POST /containers/{id}/kill;
POST /containers/{id}/update; POST /containers/{id}/rename; POST /containers/{id}/pause;
POST /containers/{id}/unpause; POST /containers/{id}/attach; GET /containers/{id}/attach/ws;
POST /containers/{id}/wait; DELETE /containers/{id}; GET /containers/{id}/archive;
HEAD /containers/{id}/archive; PUT /containers/{id}/archive; POST /containers/prune;
GET /images/json; POST /build; POST /build/prune; POST /images/create; GET /images/{name}/json;
GET /images/{name}/attestations; GET /images/{name}/history; POST /images/{name}/push;
POST /images/{name}/tag; DELETE /images/{name}; GET /images/search; POST /images/prune; POST /auth;
GET /info; GET /version; GET /_ping; HEAD /_ping; POST /commit; GET /events; GET /system/df;
GET /images/{name}/get; GET /images/get; POST /images/load; POST /containers/{id}/exec;
POST /exec/{id}/start; POST /exec/{id}/resize; GET /exec/{id}/json; GET /volumes;
POST /volumes/create; GET /volumes/{name}; PUT /volumes/{name}; DELETE /volumes/{name};
POST /volumes/prune; GET /networks; GET /networks/{id}; DELETE /networks/{id};
POST /networks/create; POST /networks/{id}/connect; POST /networks/{id}/disconnect;
POST /networks/prune; GET /plugins; GET /plugins/privileges; POST /plugins/pull;
GET /plugins/{name}/json; DELETE /plugins/{name}; POST /plugins/{name}/enable;
POST /plugins/{name}/disable; POST /plugins/{name}/upgrade; POST /plugins/create;
POST /plugins/{name}/push; POST /plugins/{name}/set; GET /nodes; GET /nodes/{id};
DELETE /nodes/{id}; POST /nodes/{id}/update; GET /swarm; POST /swarm/init; POST /swarm/join;
POST /swarm/leave; POST /swarm/update; GET /swarm/unlockkey; POST /swarm/unlock; GET /services;
POST /services/create; GET /services/{id}; DELETE /services/{id}; POST /services/{id}/update;
GET /services/{id}/logs; GET /tasks; GET /tasks/{id}; GET /tasks/{id}/logs; GET /secrets;
POST /secrets/create; GET /secrets/{id}; DELETE /secrets/{id}; POST /secrets/{id}/update;
GET /configs; POST /configs/create; GET /configs/{id}; DELETE /configs/{id};
POST /configs/{id}/update; GET /distribution/{name}/json; POST /session;
"""
#: The ones an agent may call (the BuildKit transport is ``/session`` and ``/grpc``).
ENGINE_ALLOWED = {
    "GET /containers/json",
    "POST /containers/create",
    "GET /containers/{id}/json",
    "GET /containers/{id}/top",
    "GET /containers/{id}/logs",
    "GET /containers/{id}/changes",
    "GET /containers/{id}/stats",
    "POST /containers/{id}/resize",
    "POST /containers/{id}/start",
    "POST /containers/{id}/stop",
    "POST /containers/{id}/restart",
    "POST /containers/{id}/kill",
    "POST /containers/{id}/update",
    "POST /containers/{id}/rename",
    "POST /containers/{id}/attach",
    "POST /containers/{id}/wait",
    "DELETE /containers/{id}",
    "GET /containers/{id}/archive",
    "HEAD /containers/{id}/archive",
    "PUT /containers/{id}/archive",
    "GET /images/json",
    "POST /build",
    "POST /images/create",
    "GET /images/{name}/json",
    "POST /images/{name}/tag",
    "DELETE /images/{name}",
    "GET /info",
    "GET /version",
    "GET /_ping",
    "HEAD /_ping",
    "GET /events",
    "POST /containers/{id}/exec",
    "POST /exec/{id}/start",
    "POST /exec/{id}/resize",
    "GET /exec/{id}/json",
    "GET /volumes",
    "POST /volumes/create",
    "GET /volumes/{name}",
    "DELETE /volumes/{name}",
    "GET /networks",
    "GET /networks/{id}",
    "DELETE /networks/{id}",
    "POST /networks/create",
    "POST /networks/{id}/connect",
    "POST /networks/{id}/disconnect",
    "POST /session",
}
ENGINE_ROWS = [entry.strip() for entry in ENGINE_ENDPOINTS.replace("\n", " ").split(";") if entry.strip()]


@pytest.mark.unit
class TestTheRuleTable:
    """Every endpoint of the Engine API is decided: the listed ones have a row, every other one has none."""

    @pytest.mark.parametrize("entry", ENGINE_ROWS)
    def test_an_endpoint_has_a_row_only_when_agents_may_call_it(self, entry: str) -> None:
        method, template = entry.split(" ")
        path = template.replace("{id}", "abc").replace("{name}", "busybox")

        routed = route_for(method, path)

        if entry in ENGINE_ALLOWED:
            assert routed is not None
            assert routed[0].reason is None
        else:
            assert routed is None or routed[0].reason is not None

    def test_the_buildkit_transport_has_a_row_for_the_grpc_path_too(self) -> None:
        routed = route_for("POST", "/grpc")

        assert routed is not None
        assert routed[0].upgrades == ("h2c",)

    def test_the_rows_are_frozen_and_no_two_cover_the_same_method_and_pattern(self) -> None:
        pairs = [(method, row.pattern.pattern) for row in RULES for method in row.methods]

        assert len(pairs) == len(set(pairs))
        assert isinstance(RULES, tuple)
        with pytest.raises(AttributeError):
            RULES[0].scope = "container"  # type: ignore[misc]

    def test_a_row_names_the_object_it_is_about_exactly_when_it_has_a_scope(self) -> None:
        for row in RULES:
            assert ("(?P<ref>" in row.pattern.pattern) == bool(row.scope), row.pattern.pattern

    @pytest.mark.parametrize(
        ("method", "path", "reason"),
        [
            ("POST", "/images/busybox/push", "image push is not allowed"),
            ("POST", "/images/public.ecr.aws/docker/library/busybox/push", "image push is not allowed"),
            ("POST", "/auth", "registry login is not allowed"),
            ("POST", "/plugins/pull", "this endpoint is not allowed for agent sessions"),
            ("POST", "/swarm/init", "this endpoint is not allowed for agent sessions"),
            ("POST", "/commit", "this endpoint is not allowed for agent sessions"),
            ("GET", "/containers/abc/export", "this endpoint is not allowed for agent sessions"),
            ("POST", "/containers/prune", "this endpoint is not allowed for agent sessions"),
            ("POST", "/images/load", "this endpoint is not allowed for agent sessions"),
            ("GET", "/system/df", "this endpoint is not allowed for agent sessions"),
            ("PUT", "/volumes/abc", "this endpoint is not allowed for agent sessions"),
            ("GET", "/session", "this endpoint is not allowed for agent sessions"),
            ("DELETE", "/_ping", "this endpoint is not allowed for agent sessions"),
            ("get", "/_ping", "this endpoint is not allowed for agent sessions"),
        ],
    )
    def test_an_endpoint_with_no_allowed_row_is_refused_with_its_own_words(
        self, world: World, method: str, path: str, reason: str
    ) -> None:
        refused(world.decide(method, path), reason)
        assert world.lookup.calls == []


@pytest.mark.unit
class TestTheMountRule:
    """A bind source is allowed only inside the roots, never over a hidden place, and read-only over a protected one."""

    @staticmethod
    def sources(world: World) -> list[tuple[str, bool, str]]:
        aws, gh, ws_config = world.home / ".aws", world.home / ".config" / "gh", world.workspace / "backlog" / "config"
        hidden = "bind source {x} contains or lies inside the hidden location {p}"
        protected = "bind source {x} contains {p}, which agent sessions may not write; mount it read-only"
        return [
            ("/", False, hidden.format(x="/", p=aws)),
            ("/", True, hidden.format(x="/", p=aws)),
            (str(world.home), False, hidden.format(x=world.home, p=aws)),
            (str(gh), False, hidden.format(x=gh, p=gh)),
            (str(world.home / ".ssh"), True, hidden.format(x=world.home / ".ssh", p=world.home / ".ssh")),
            (str(aws), False, hidden.format(x=aws, p=aws)),
            (str(world.socket), False, hidden.format(x=world.socket, p=world.socket)),
            (str(world.checkout / "escape"), False, hidden.format(x=world.checkout / "escape", p=aws)),
            ("relative/path", False, "bind source relative/path is not an absolute path"),
            ("~/data", False, "bind source ~/data is not an absolute path"),
            ("", False, "bind source  is not an absolute path"),
            ("/etc", False, "bind source /etc is outside the allowed mount roots"),
            (
                str(world.home / "work"),
                False,
                "bind source " + str(world.home / "work") + " is outside the allowed mount roots",
            ),
            (str(world.workspace), False, protected.format(x=world.workspace, p=ws_config)),
            (str(ws_config / "operator.yaml"), False, protected.format(x=ws_config / "operator.yaml", p=ws_config)),
            (
                str(world.checkout / "away"),
                False,
                f"bind source {world.checkout / 'away'} is outside the allowed mount roots",
            ),
        ]

    @pytest.mark.parametrize("form", ["binds", "mounts"])
    @pytest.mark.parametrize("index", range(16))
    def test_a_source_that_may_not_be_bound_is_refused_with_its_words_in_both_forms(
        self, world: World, form: str, index: int
    ) -> None:
        source, read_only, reason = self.sources(world)[index]

        if form == "binds":
            decision = world.host_config(Binds=[f"{source}:/mnt:ro" if read_only else f"{source}:/mnt"])
        else:
            decision = world.host_config(
                Mounts=[{"Type": "bind", "Source": source, "Target": "/mnt", "ReadOnly": read_only}]
            )

        refused(decision, reason)

    @pytest.mark.parametrize("form", ["binds", "mounts"])
    @pytest.mark.parametrize(
        ("where", "read_only"),
        [
            ("workspace", True),
            ("workspace/src", False),
            ("workspace/src/new/not-yet", False),
            ("checkout", False),
            ("run_tmp", False),
            ("fixtures", False),
            ("config", True),
        ],
    )
    def test_a_source_inside_the_roots_is_allowed_and_a_protected_one_only_read_only(
        self, world: World, form: str, where: str, read_only: bool
    ) -> None:
        source = {
            "workspace": world.workspace,
            "workspace/src": world.workspace / "src",
            "workspace/src/new/not-yet": world.workspace / "src" / "new" / "not-yet",
            "checkout": world.checkout,
            "run_tmp": world.run_tmp,
            "fixtures": world.fixtures,
            "config": world.workspace / "backlog" / "config",
        }[where]

        if form == "binds":
            decision = world.host_config(Binds=[f"{source}:/mnt:ro" if read_only else f"{source}:/mnt"])
        else:
            decision = world.host_config(
                Mounts=[{"Type": "bind", "Source": str(source), "Target": "/mnt", "ReadOnly": read_only}]
            )

        allowed(decision)

    @pytest.mark.parametrize("option", ["ro", "readonly", "ro,z", "z,ro", "rw,ro"])
    def test_a_bind_marked_read_only_in_any_option_position_may_cover_a_protected_place(
        self, world: World, option: str
    ) -> None:
        allowed(world.host_config(Binds=[f"{world.workspace}:/w:{option}"]))

    @pytest.mark.parametrize("option", ["rw", "z", "rw,z", "nocopy", ""])
    def test_a_bind_not_marked_read_only_over_a_protected_place_is_refused(self, world: World, option: str) -> None:
        decision = world.host_config(Binds=[f"{world.workspace}:/w:{option}"])

        assert decision.reason is not None
        assert "which agent sessions may not write; mount it read-only" in decision.reason

    @pytest.mark.parametrize("propagation", ["shared", "rshared"])
    def test_a_shared_propagation_is_refused_in_both_forms(self, world: World, propagation: str) -> None:
        reason = f"bind propagation {propagation} is not allowed"

        refused(world.host_config(Binds=[f"{world.workspace}:/w:ro,{propagation}"]), reason)
        refused(
            world.host_config(
                Mounts=[
                    {
                        "Type": "bind",
                        "Source": str(world.workspace),
                        "Target": "/w",
                        "ReadOnly": True,
                        "BindOptions": {"Propagation": propagation},
                    }
                ]
            ),
            reason,
        )

    @pytest.mark.parametrize("propagation", ["private", "rprivate", "slave", "rslave", ""])
    def test_any_other_propagation_is_allowed(self, world: World, propagation: str) -> None:
        allowed(
            world.host_config(
                Mounts=[
                    {
                        "Type": "bind",
                        "Source": str(world.checkout),
                        "Target": "/w",
                        "BindOptions": {"Propagation": propagation},
                    }
                ]
            )
        )

    def test_a_path_alone_in_binds_is_an_anonymous_volume(self, world: World) -> None:
        allowed(world.host_config(Binds=["/var/lib/data"]))

    def test_a_source_with_a_control_character_is_shown_sanitized_and_bounded(self, world: World) -> None:
        long_source = "/etc/" + "x" * (DOCKER_PROXY_LOGGED_PATH_MAX_CHARS + 20)

        refused(
            world.host_config(Binds=["/etc\nX\x1b[0m:/m"]), "bind source /etc?X?[0m is outside the allowed mount roots"
        )
        refused(
            world.host_config(Binds=[f"{long_source}:/m"]),
            f"bind source {long_source[:DOCKER_PROXY_LOGGED_PATH_MAX_CHARS]} is outside the allowed mount roots",
        )

    def test_a_non_string_entry_of_binds_is_refused(self, world: World) -> None:
        refused(world.host_config(Binds=[1]), "bind source  is not an absolute path")

    def test_a_source_is_compared_without_letter_case_when_the_policy_says_so(self, world: World) -> None:
        policy = MountPolicy(roots=(world.workspace,), deny_read=(world.home / ".AWS",), ignore_case=True)
        context = RuleContext(SESSION, policy, world.lookup)
        body = json.dumps({"Image": "x", "HostConfig": {"Binds": [f"{world.home / '.aws'}:/m"]}}).encode()

        decision = evaluate(Request("POST", "/containers/create", body=body), context)

        assert decision.reason is not None
        assert "contains or lies inside the hidden location" in decision.reason
        upper = json.dumps({"Image": "x", "HostConfig": {"Binds": [f"{str(world.workspace).upper()}:/m"]}}).encode()
        assert evaluate(Request("POST", "/containers/create", body=upper), context).reason is None

    def test_a_source_is_compared_with_letter_case_otherwise(self, world: World) -> None:
        body = {"Image": "x", "HostConfig": {"Binds": [f"{str(world.workspace).upper()}:/m"]}}

        decision = world.decide("POST", "/containers/create", body)

        assert decision.reason is not None
        assert "is outside the allowed mount roots" in decision.reason


@pytest.mark.unit
class TestVolumes:
    """A named volume may be used only when it is the session's: labelled, or mounted by a session container."""

    @pytest.mark.parametrize("name", ["v1", "vm"])
    def test_a_session_volume_is_allowed_by_name_in_binds_and_in_mounts(self, world: World, name: str) -> None:
        allowed(world.host_config(Binds=[f"{name}:/data"]))
        allowed(world.host_config(Mounts=[{"Type": "volume", "Source": name, "Target": "/data"}]))

    @pytest.mark.parametrize("name", ["vx", "missing"])
    def test_any_other_named_volume_is_refused_with_the_command_that_makes_it(self, world: World, name: str) -> None:
        reason = f"volume {name} is not a session volume; create it first with docker volume create"

        refused(world.host_config(Binds=[f"{name}:/data"]), reason)
        refused(world.host_config(Mounts=[{"Type": "volume", "Source": name, "Target": "/data"}]), reason)

    def test_an_anonymous_volume_in_mounts_is_allowed(self, world: World) -> None:
        allowed(world.host_config(Mounts=[{"Type": "volume", "Target": "/data"}]))

    def test_volume_driver_options_in_a_mount_are_refused(self, world: World) -> None:
        mount = {"Type": "volume", "Source": "v1", "Target": "/d", "VolumeOptions": {"DriverConfig": {"Name": "x"}}}

        refused(world.host_config(Mounts=[mount]), "volume driver options are not allowed")

    @pytest.mark.parametrize("kind", ["tmpfs", "image"])
    def test_tmpfs_and_image_mounts_are_allowed(self, world: World, kind: str) -> None:
        allowed(world.host_config(Mounts=[{"Type": kind, "Source": "x" if kind == "image" else "", "Target": "/t"}]))

    @pytest.mark.parametrize("kind", ["npipe", "cluster", "", None, "BIND"])
    def test_any_other_mount_type_is_refused(self, world: World, kind: str | None) -> None:
        refused(
            world.host_config(Mounts=[{"Type": kind, "Source": str(world.workspace), "Target": "/t"}]),
            f"mount type {kind} is not allowed",
        )

    def test_a_volume_mounted_by_a_session_container_counts_only_by_its_name(self, world: World) -> None:
        world.lookup.add("volume", "stranger", labelled(None, Name="stranger"))

        refused(
            world.host_config(Binds=["stranger:/data"]),
            "volume stranger is not a session volume; create it first with docker volume create",
        )

    def test_a_document_with_no_name_is_not_taken_for_the_volume_of_a_bind_mount(self, world: World) -> None:
        """A bind mount in a container summary has no ``Name`` either; two missing names are not a match."""
        world.lookup.add("volume", "nameless", labelled(None))

        refused(
            world.host_config(Binds=["nameless:/data"]),
            "volume nameless is not a session volume; create it first with docker volume create",
        )


def cases(*rows: tuple[Any, ...]) -> list[Any]:
    """Parametrize rows, each with an id made of its position and its first value."""
    return [pytest.param(*row, id=f"{index}-{str(row[0])[:24]}") for index, row in enumerate(rows)]


def words(text: str) -> list[str]:
    return text.split()


#: Every key of ``HostConfig`` in the Engine API reference for version 1.57, written here from the reference.
HOST_CONFIG_KEYS_V157 = words("""
CpuShares Memory CgroupParent BlkioWeight BlkioWeightDevice BlkioDeviceReadBps BlkioDeviceWriteBps
BlkioDeviceReadIOps BlkioDeviceWriteIOps CpuPeriod CpuQuota CpuRealtimePeriod CpuRealtimeRuntime CpusetCpus
CpusetMems Devices DeviceCgroupRules DeviceRequests MemoryReservation MemorySwap MemorySwappiness NanoCpus
OomKillDisable Init PidsLimit Ulimits CpuCount CpuPercent IOMaximumIOps IOMaximumBandwidth Binds ContainerIDFile
LogConfig NetworkMode PortBindings RestartPolicy AutoRemove VolumeDriver VolumesFrom Mounts ConsoleSize
Annotations CapAdd CapDrop CgroupnsMode Dns DnsOptions DnsSearch ExtraHosts GroupAdd IpcMode Cgroup Links
OomScoreAdj PidMode Privileged PublishAllPorts ReadonlyRootfs SecurityOpt StorageOpt Tmpfs UTSMode UsernsMode
ShmSize Sysctls Runtime Umask Isolation MaskedPaths ReadonlyPaths
""")


@pytest.mark.unit
class TestHostConfig:
    """``HostConfig`` is classified key by key; a key that is not in the data is refused."""

    def test_every_key_of_the_engine_reference_is_classified_and_no_other_is(self) -> None:
        assert len(HOST_CONFIG_KEYS_V157) == 70
        assert set(HOST_CONFIG_RULES) == set(HOST_CONFIG_KEYS_V157)

    @pytest.mark.parametrize(
        ("key", "value", "reason"),
        cases(
            ("Privileged", True, "privileged mode is not allowed"),
            ("CapAdd", ["SYS_ADMIN"], "capability SYS_ADMIN is not allowed"),
            ("CapAdd", ["CHOWN", "ALL"], "capability ALL is not allowed"),
            ("CapAdd", ["CAP_CHOWN"], "capability CAP_CHOWN is not allowed"),
            ("CapAdd", ["chown"], "capability chown is not allowed"),
            ("Devices", [{"PathOnHost": "/dev/sda", "PathInContainer": "/dev/sda"}], "devices are not allowed"),
            ("DeviceCgroupRules", ["c 1:3 mr"], "devices are not allowed"),
            ("DeviceRequests", [{"Driver": "nvidia", "Count": -1}], "devices are not allowed"),
            ("NetworkMode", "host", "host network is not allowed"),
            ("NetworkMode", "container:other", "network mode container:other is not allowed"),
            ("NetworkMode", "container:missing", "network mode container:missing is not allowed"),
            ("NetworkMode", "nx", "network nx is not a session network"),
            ("NetworkMode", "elsewhere", "network elsewhere is not a session network"),
            ("PidMode", "host", "host pid namespace is not allowed"),
            ("IpcMode", "host", "host ipc namespace is not allowed"),
            ("UTSMode", "host", "host uts namespace is not allowed"),
            ("UsernsMode", "host", "host userns namespace is not allowed"),
            ("CgroupnsMode", "host", "host cgroup namespace is not allowed"),
            ("PidMode", "container:other", "HostConfig field PidMode is not allowed"),
            ("IpcMode", "container:missing", "HostConfig field IpcMode is not allowed"),
            ("UTSMode", "container:c1", "HostConfig field UTSMode is not allowed"),
            ("IpcMode", "weird", "HostConfig field IpcMode is not allowed"),
            ("SecurityOpt", ["seccomp=unconfined"], "security option seccomp=unconfined is not allowed"),
            ("SecurityOpt", ["apparmor=unconfined"], "security option apparmor=unconfined is not allowed"),
            ("SecurityOpt", ["label=disable"], "security option label=disable is not allowed"),
            ("SecurityOpt", ["systempaths=unconfined"], "security option systempaths=unconfined is not allowed"),
            ("SecurityOpt", ["no-new-privileges", "seccomp=x"], "security option seccomp=x is not allowed"),
            ("Sysctls", {"net.ipv4.ip_forward": "1"}, "sysctls are not allowed"),
            ("Runtime", "nvidia", "a non-default runtime is not allowed"),
            ("VolumesFrom", ["other"], "volumes from other are not allowed outside the session"),
            ("VolumesFrom", ["c1", "plain:ro"], "volumes from plain are not allowed outside the session"),
            ("VolumesFrom", ["nobody"], "volumes from nobody are not allowed outside the session"),
            ("LogConfig", {"Type": "syslog"}, "log driver syslog is not allowed"),
            ("LogConfig", {"Type": "json-file", "Extra": 1}, "field Extra is not allowed in LogConfig"),
            ("VolumeDriver", "rexray", "volume driver rexray is not allowed"),
            ("Links", ["c1:alias"], "HostConfig field Links is not allowed"),
            ("MaskedPaths", ["/proc/kcore"], "HostConfig field MaskedPaths is not allowed"),
            ("ReadonlyPaths", ["/proc/sys"], "HostConfig field ReadonlyPaths is not allowed"),
            ("CgroupParent", "/system.slice", "HostConfig field CgroupParent is not allowed"),
            ("Cgroup", "other", "HostConfig field Cgroup is not allowed"),
            ("StorageOpt", {"size": "1g"}, "HostConfig field StorageOpt is not allowed"),
            ("Isolation", "hyperv", "HostConfig field Isolation is not allowed"),
            ("Annotations", {"a": "b"}, "HostConfig field Annotations is not allowed"),
            ("ContainerIDFile", "/tmp/cid", "HostConfig field ContainerIDFile is not allowed"),
            ("OomScoreAdj", -500, "HostConfig field OomScoreAdj is not allowed"),
            ("OomScoreAdj", True, "HostConfig field OomScoreAdj is not allowed"),
            ("OomScoreAdj", "5", "HostConfig field OomScoreAdj is not allowed"),
            ("FutureField", True, "HostConfig field FutureField is not allowed"),
            ("privileged", True, "HostConfig field privileged is not allowed"),
            ("PRIVILEGED", True, "HostConfig field PRIVILEGED is not allowed"),
            ("binds", ["/:/m"], "HostConfig field binds is not allowed"),
            ("Binds", "not-a-list", "field Binds is not allowed in HostConfig"),
            ("CapAdd", "CHOWN", "field CapAdd is not allowed in HostConfig"),
            ("SecurityOpt", {"a": 1}, "field SecurityOpt is not allowed in HostConfig"),
            ("Mounts", {"a": 1}, "field Mounts is not allowed in HostConfig"),
            ("RestartPolicy", {"Name": "no", "Extra": 1}, "field Extra is not allowed in RestartPolicy"),
            ("RestartPolicy", "always", "field RestartPolicy is not allowed in RestartPolicy"),
        ),
    )
    def test_a_field_that_could_reach_the_host_is_refused_with_its_own_words(
        self, world: World, key: str, value: Any, reason: str
    ) -> None:
        refused(world.host_config(**{key: value}), reason)

    @pytest.mark.parametrize(
        ("key", "value"),
        cases(
            ("Privileged", False),
            ("CapAdd", list(DOCKER_ALLOWED_CAPABILITIES)),
            ("CapDrop", ["ALL"]),
            ("NetworkMode", "bridge"),
            ("NetworkMode", "default"),
            ("NetworkMode", "none"),
            ("NetworkMode", ""),
            ("NetworkMode", "n1"),
            ("NetworkMode", "container:c1"),
            ("PidMode", "container:c1"),
            ("IpcMode", "container:c1"),
            ("IpcMode", "private"),
            ("IpcMode", "shareable"),
            ("IpcMode", "none"),
            ("CgroupnsMode", "private"),
            ("PidMode", ""),
            ("SecurityOpt", ["no-new-privileges"]),
            ("SecurityOpt", ["no-new-privileges:true", "no-new-privileges=false"]),
            ("VolumesFrom", ["c1", "c1:ro"]),
            ("LogConfig", {"Type": "json-file", "Config": {"max-size": "10m"}}),
            ("LogConfig", {"Type": "local"}),
            ("LogConfig", {"Type": "none"}),
            ("LogConfig", {"Type": ""}),
            ("VolumeDriver", "local"),
            ("OomScoreAdj", 0),
            ("OomScoreAdj", 500),
            ("Memory", 67108864),
            ("PortBindings", {"80/tcp": [{"HostIp": "", "HostPort": "8080"}]}),
            ("ExtraHosts", ["a:1.1.1.1", "gw:host-gateway"]),
            ("Tmpfs", {"/run": "rw,size=1m"}),
            ("Dns", ["1.1.1.1"]),
            ("RestartPolicy", {"Name": "on-failure", "MaximumRetryCount": 3}),
            ("Ulimits", [{"Name": "nofile", "Soft": 1, "Hard": 2}]),
            ("ReadonlyRootfs", True),
            ("Init", True),
            ("ShmSize", 67108864),
            ("GroupAdd", ["audio"]),
            ("AutoRemove", True),
            ("PublishAllPorts", True),
        ),
    )
    def test_a_field_that_is_safe_is_allowed(self, world: World, key: str, value: Any) -> None:
        allowed(world.host_config(**{key: value}))

    def test_the_empty_values_a_docker_client_sends_for_unset_fields_are_allowed(self, world: World) -> None:
        empty = {
            "Runtime": "",
            "Isolation": "",
            "CgroupParent": "",
            "Cgroup": "",
            "VolumeDriver": "",
            "ContainerIDFile": "",
            "MaskedPaths": None,
            "ReadonlyPaths": None,
            "Links": None,
            "Sysctls": None,
            "StorageOpt": None,
            "Annotations": None,
            "Devices": None,
            "DeviceCgroupRules": None,
            "DeviceRequests": None,
            "OomScoreAdj": 0,
            "Privileged": False,
            "CapAdd": None,
            "Binds": None,
            "Mounts": None,
            "VolumesFrom": None,
            "SecurityOpt": None,
            "NetworkMode": "",
            "IpcMode": "",
            "PidMode": "",
            "UTSMode": "",
            "UsernsMode": "",
            "CgroupnsMode": "",
        }

        allowed(world.host_config(**empty))

    def test_a_host_config_that_is_not_an_object_is_refused_by_name(self, world: World) -> None:
        refused(world.create(HostConfig=["Privileged"]), "field HostConfig is not allowed in the container create body")


@pytest.mark.unit
class TestKeysAreMatchedExactly:
    """The daemon matches names in any letter case and keeps the last of a repeated key; the proxy matches exactly."""

    @pytest.mark.parametrize(
        ("body", "reason"),
        cases(
            (
                {"Image": "x", "hostconfig": {"Privileged": True}},
                "field hostconfig is not allowed in the container create body",
            ),
            (
                {"Image": "x", "HOSTCONFIG": {"Privileged": True}},
                "field HOSTCONFIG is not allowed in the container create body",
            ),
            ({"Image": "x", "HostConfig": {"privileged": True}}, "HostConfig field privileged is not allowed"),
            ({"Image": "x", "HostConfig": {"binds": ["/:/m"]}}, "HostConfig field binds is not allowed"),
            ({"Image": "x", "labels": {"a": "b"}}, "field labels is not allowed in the container create body"),
            ({"Image": "x", "FutureField": 1}, "field FutureField is not allowed in the container create body"),
            (
                {"Image": "x", "HostConfig": {"Mounts": [{"Type": "tmpfs", "Target": "/t", "Foo": 1}]}},
                "field Foo is not allowed in a mount",
            ),
            (
                {
                    "Image": "x",
                    "HostConfig": {"Mounts": [{"Type": "tmpfs", "Target": "/t", "TmpfsOptions": {"Foo": 1}}]},
                },
                "field Foo is not allowed in TmpfsOptions",
            ),
            (
                {
                    "Image": "x",
                    "HostConfig": {"Mounts": [{"Type": "volume", "Target": "/t", "VolumeOptions": {"Foo": 1}}]},
                },
                "field Foo is not allowed in VolumeOptions",
            ),
            (
                {
                    "Image": "x",
                    "HostConfig": {"Mounts": [{"Type": "image", "Target": "/t", "ImageOptions": {"Foo": 1}}]},
                },
                "field Foo is not allowed in ImageOptions",
            ),
            (
                {"Image": "x", "HostConfig": {"Mounts": [{"Type": "bind", "Target": "/t", "BindOptions": {"Foo": 1}}]}},
                "field Foo is not allowed in BindOptions",
            ),
            ({"Image": "x", "NetworkingConfig": {"Foo": 1}}, "field Foo is not allowed in NetworkingConfig"),
            (
                {"Image": "x", "NetworkingConfig": {"EndpointsConfig": {"bridge": {"Foo": 1}}}},
                "field Foo is not allowed in an endpoint object",
            ),
            (
                {"Image": "x", "NetworkingConfig": {"EndpointsConfig": {"bridge": {"IPAMConfig": {"Foo": 1}}}}},
                "field Foo is not allowed in IPAMConfig",
            ),
            (
                {"Image": "x", "NetworkingConfig": {"EndpointsConfig": {"bridge": {"Links": ["c1:a"]}}}},
                "field Links is not allowed in an endpoint object",
            ),
        ),
    )
    def test_a_key_that_is_not_exactly_a_known_name_is_refused_naming_it(
        self, world: World, body: dict[str, Any], reason: str
    ) -> None:
        refused(world.decide("POST", "/containers/create", body), reason)

    @pytest.mark.parametrize(
        ("raw", "key"),
        cases(
            (b'{"Image": "x", "HostConfig": {"Privileged": false, "Privileged": true}}', "Privileged"),
            (b'{"Image": "x", "Image": "y"}', "Image"),
            (b'{"Image": "x", "Labels": {"a": "1", "a": "2"}}', "a"),
            (b'{"Image": "x", "HostConfig": {"CapAdd": [], "CapAdd": ["SYS_ADMIN"]}}', "CapAdd"),
        ),
    )
    def test_a_repeated_key_is_refused_naming_it(self, world: World, raw: bytes, key: str) -> None:
        refused(world.decide("POST", "/containers/create", raw), f"the request body has the duplicate key {key}")

    @pytest.mark.parametrize(
        ("path", "body", "reason"),
        cases(
            (
                "/containers/c1/exec",
                {"Cmd": ["ls"], "FutureField": 1},
                "field FutureField is not allowed in the exec create body",
            ),
            ("/containers/c1/exec", {"Cmd": ["ls"], "cmd": ["id"]}, "field cmd is not allowed in the exec create body"),
            ("/exec/e1/start", {"Detach": False, "Foo": 1}, "field Foo is not allowed in the exec start body"),
            ("/containers/c1/update", {"Memory": 1, "Foo": 1}, "field Foo is not allowed in the update body"),
            ("/volumes/create", {"Name": "v", "Foo": 1}, "field Foo is not allowed in the volume create body"),
            ("/networks/create", {"Name": "n", "Foo": 1}, "field Foo is not allowed in the network create body"),
            (
                "/networks/n1/connect",
                {"Container": "c1", "Foo": 1},
                "field Foo is not allowed in the network connect body",
            ),
            (
                "/networks/n1/disconnect",
                {"Container": "c1", "Foo": 1},
                "field Foo is not allowed in the network disconnect body",
            ),
        ),
    )
    def test_the_other_bodies_match_their_keys_exactly_too(
        self, world: World, path: str, body: dict[str, Any], reason: str
    ) -> None:
        refused(world.decide("POST", path, body), reason)

    def test_the_same_create_body_with_every_key_spelled_exactly_passes(self, world: World) -> None:
        body = {
            "Image": "busybox",
            "Cmd": ["sleep", "1"],
            "Labels": {"com.docker.compose.project": "p"},
            "HostConfig": {
                "Binds": [f"{world.workspace}:/w:ro", "v1:/d"],
                "NetworkMode": "n1",
                "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
                "CapAdd": ["CHOWN"],
                "LogConfig": {"Type": "json-file", "Config": {}},
                "Mounts": [
                    {"Type": "volume", "Source": "v1", "Target": "/e", "VolumeOptions": {"NoCopy": False}},
                    {"Type": "tmpfs", "Target": "/t", "TmpfsOptions": {"SizeBytes": 1024}},
                    {
                        "Type": "bind",
                        "Source": str(world.checkout),
                        "Target": "/c",
                        "BindOptions": {"CreateMountpoint": True},
                    },
                ],
                "PortBindings": {"80/tcp": [{"HostPort": "8080"}]},
                "Memory": 67108864,
            },
            "NetworkingConfig": {"EndpointsConfig": {"n1": {"Aliases": ["web"], "IPAMConfig": None}}},
        }

        allowed(world.decide("POST", "/containers/create", body))

    def test_the_networks_of_the_networking_config_are_checked_like_the_network_mode(self, world: World) -> None:
        def attach(name: str) -> Decision:
            return world.create(NetworkingConfig={"EndpointsConfig": {name: {}}})

        refused(attach("nx"), "network nx is not a session network")
        refused(attach("host"), "host network is not allowed")
        refused(attach("container:other"), "network mode container:other is not allowed")
        allowed(attach("n1"))
        allowed(attach("bridge"))


def sent(decision: Decision) -> dict[str, Any]:
    """The body that the proxy would forward for an allowed *decision*."""
    assert decision.body is not None
    parsed = json.loads(decision.body)
    assert isinstance(parsed, dict)
    return parsed


@pytest.mark.unit
class TestTheSessionLabel:
    """Everything made through the proxy carries the label of the session; the agent's own value is overwritten."""

    @pytest.mark.parametrize(
        ("path", "name"),
        [("/containers/create", "container"), ("/volumes/create", "volume"), ("/networks/create", "network")],
    )
    def test_the_label_is_added_when_the_body_has_none(self, world: World, path: str, name: str) -> None:
        body: dict[str, Any] = {"Image": "busybox"} if name == "container" else {"Name": "made"}

        assert sent(allowed(world.decide("POST", path, body))) == {**body, "Labels": {LABEL: SESSION}}

    @pytest.mark.parametrize("path", ["/containers/create", "/volumes/create", "/networks/create"])
    @pytest.mark.parametrize("labels", [None, {}])
    def test_empty_labels_are_replaced_by_the_label(self, world: World, path: str, labels: object) -> None:
        body = (
            {"Image": "busybox", "Labels": labels} if path == "/containers/create" else {"Name": "x", "Labels": labels}
        )

        assert sent(allowed(world.decide("POST", path, body)))["Labels"] == {LABEL: SESSION}

    @pytest.mark.parametrize("path", ["/containers/create", "/volumes/create", "/networks/create"])
    @pytest.mark.parametrize("hostile", [OTHER_SESSION, "", "x", SESSION])
    def test_a_value_of_the_agent_for_the_session_key_is_overwritten_and_other_labels_are_kept(
        self, world: World, path: str, hostile: str
    ) -> None:
        labels = {LABEL: hostile, "com.example.keep": "1", "other": "2"}
        body = (
            {"Image": "busybox", "Labels": labels} if path == "/containers/create" else {"Name": "x", "Labels": labels}
        )

        result = sent(allowed(world.decide("POST", path, body)))

        assert result["Labels"] == {LABEL: SESSION, "com.example.keep": "1", "other": "2"}
        assert {key: value for key, value in result.items() if key != "Labels"} == {
            key: value for key, value in body.items() if key != "Labels"
        }

    @pytest.mark.parametrize(
        ("path", "where"),
        [
            ("/containers/create", "the container create body"),
            ("/volumes/create", "the volume create body"),
            ("/networks/create", "the network create body"),
        ],
    )
    @pytest.mark.parametrize("labels", [["a=b"], "a=b", 5])
    def test_labels_that_are_not_an_object_are_refused(
        self, world: World, path: str, where: str, labels: object
    ) -> None:
        body = (
            {"Image": "busybox", "Labels": labels} if path == "/containers/create" else {"Name": "x", "Labels": labels}
        )

        refused(world.decide("POST", path, body), f"field Labels is not allowed in {where}")

    def test_a_body_that_needs_no_label_is_forwarded_as_it_came(self, world: World) -> None:
        for path, body in [
            ("/containers/c1/exec", {"Cmd": ["ls"]}),
            ("/exec/e1/start", {"Detach": True}),
            ("/containers/c1/update", {"Memory": 1}),
            ("/networks/n1/connect", {"Container": "c1"}),
            ("/networks/n1/disconnect", {"Container": "c1", "Force": True}),
        ]:
            decision = allowed(world.decide("POST", path, body))
            assert decision.body is None
            assert decision.query is None


@pytest.mark.unit
class TestObjectsOfTheSession:
    """A request about a container, exec instance, volume or network is allowed only for an object of the session."""

    CONTAINER_REQUESTS: ClassVar[list[tuple[str, str]]] = [
        ("GET", "/containers/{}/json"),
        ("POST", "/containers/{}/start"),
        ("POST", "/containers/{}/stop"),
        ("POST", "/containers/{}/kill"),
        ("POST", "/containers/{}/restart"),
        ("POST", "/containers/{}/rename"),
        ("POST", "/containers/{}/wait"),
        ("POST", "/containers/{}/resize"),
        ("GET", "/containers/{}/logs"),
        ("GET", "/containers/{}/top"),
        ("GET", "/containers/{}/stats"),
        ("GET", "/containers/{}/changes"),
        ("GET", "/containers/{}/archive"),
        ("HEAD", "/containers/{}/archive"),
        ("PUT", "/containers/{}/archive"),
        ("POST", "/containers/{}/attach"),
        ("POST", "/containers/{}/update"),
        ("POST", "/containers/{}/exec"),
        ("DELETE", "/containers/{}"),
    ]

    @pytest.mark.parametrize(("method", "template"), CONTAINER_REQUESTS)
    def test_a_container_of_the_session_is_allowed(self, world: World, method: str, template: str) -> None:
        allowed(world.decide(method, template.format("c1"), {}))

    @pytest.mark.parametrize("name", ["other", "plain"])
    @pytest.mark.parametrize(("method", "template"), CONTAINER_REQUESTS)
    def test_a_container_of_another_session_or_of_none_is_refused(
        self, world: World, method: str, template: str, name: str
    ) -> None:
        refused(world.decide(method, template.format(name), {}), f"container {name} does not belong to this session")

    @pytest.mark.parametrize(("method", "template"), CONTAINER_REQUESTS)
    def test_a_container_that_does_not_exist_is_left_to_the_daemon_to_answer(
        self, world: World, method: str, template: str
    ) -> None:
        allowed(world.decide(method, template.format("ghost"), {}))

        assert set(world.lookup.calls) == {("container", "ghost")}

    def test_an_exec_instance_belongs_to_the_session_through_its_container(self, world: World) -> None:
        allowed(world.decide("GET", "/exec/e1/json"))
        allowed(world.decide("POST", "/exec/e1/start", {}))
        allowed(world.decide("POST", "/exec/e1/resize"))
        for method, template in [("GET", "/exec/{}/json"), ("POST", "/exec/{}/start"), ("POST", "/exec/{}/resize")]:
            refused(world.decide(method, template.format("e2"), {}), "exec instance e2 does not belong to this session")

    def test_an_exec_instance_whose_container_is_gone_or_unnamed_is_refused(self, world: World) -> None:
        world.lookup.add("exec", "e3", {"ContainerID": "ghost"})
        world.lookup.add("exec", "e4", {})

        refused(world.decide("GET", "/exec/e3/json"), "exec instance e3 does not belong to this session")
        refused(world.decide("GET", "/exec/e4/json"), "None is not a valid identifier")

    def test_an_exec_instance_that_does_not_exist_is_left_to_the_daemon(self, world: World) -> None:
        allowed(world.decide("GET", "/exec/e9/json"))

    @pytest.mark.parametrize("name", ["v1", "vm"])
    @pytest.mark.parametrize("method", ["GET", "DELETE"])
    def test_a_volume_of_the_session_is_allowed_by_its_label_or_by_a_session_container_mounting_it(
        self, world: World, method: str, name: str
    ) -> None:
        allowed(world.decide(method, f"/volumes/{name}"))

    @pytest.mark.parametrize("method", ["GET", "DELETE"])
    def test_a_volume_of_another_session_is_refused(self, world: World, method: str) -> None:
        refused(world.decide(method, "/volumes/vx"), "volume vx does not belong to this session")

    @pytest.mark.parametrize(("method", "path"), [("GET", "/volumes/ghost"), ("DELETE", "/networks/ghost")])
    def test_a_volume_or_network_that_does_not_exist_is_left_to_the_daemon(
        self, world: World, method: str, path: str
    ) -> None:
        allowed(world.decide(method, path))

    @pytest.mark.parametrize("method", ["GET", "DELETE"])
    def test_a_network_of_the_session_is_allowed_and_another_is_refused(self, world: World, method: str) -> None:
        allowed(world.decide(method, "/networks/n1"))
        refused(world.decide(method, "/networks/nx"), "network nx does not belong to this session")

    @pytest.mark.parametrize("operation", ["connect", "disconnect"])
    def test_a_network_and_the_container_joined_to_it_must_both_be_the_session_s(
        self, world: World, operation: str
    ) -> None:
        path = f"/networks/{{}}/{operation}"

        allowed(world.decide("POST", path.format("n1"), {"Container": "c1"}))
        refused(
            world.decide("POST", path.format("nx"), {"Container": "c1"}), "network nx does not belong to this session"
        )
        refused(
            world.decide("POST", path.format("n1"), {"Container": "other"}),
            "container other does not belong to this session",
        )
        refused(
            world.decide("POST", path.format("n1"), {"Container": "ghost"}),
            "container ghost does not belong to this session",
        )

    @pytest.mark.parametrize("container", ["abc?all=1", "", "a b", 5, None, ["c1"], "x" * 300])
    def test_the_container_of_a_network_request_must_be_a_plain_name(self, world: World, container: object) -> None:
        decision = world.decide("POST", "/networks/n1/connect", {"Container": container})

        assert decision.reason == f"{sanitize(container)} is not a valid identifier"
        assert not any(kind == "container" for kind, _ in world.lookup.calls)

    def test_a_connect_to_a_network_that_does_not_exist_is_left_to_the_daemon(self, world: World) -> None:
        allowed(world.decide("POST", "/networks/ghost/connect", {"Container": "c1"}))

    def test_the_endpoint_of_a_connect_is_checked_like_the_one_of_a_create(self, world: World) -> None:
        connect = "/networks/n1/connect"

        allowed(world.decide("POST", connect, {"Container": "c1", "EndpointConfig": {"Aliases": ["web"]}}))
        refused(
            world.decide("POST", connect, {"Container": "c1", "EndpointConfig": {"Links": ["other:x"]}}),
            "field Links is not allowed in an endpoint object",
        )
        refused(
            world.decide("POST", connect, {"Container": "c1", "EndpointConfig": {"Foo": 1}}),
            "field Foo is not allowed in an endpoint object",
        )

    @pytest.mark.parametrize(
        "request_",
        [
            ("GET", "/containers/c1/json"),
            ("GET", "/exec/e1/json"),
            ("GET", "/volumes/v1"),
            ("DELETE", "/networks/n1"),
            ("POST", "/networks/n1/connect"),
        ],
    )
    def test_a_daemon_that_does_not_answer_is_an_upstream_error_never_a_decision(
        self, world: World, request_: tuple[str, str]
    ) -> None:
        world.lookup.down = True

        with pytest.raises(UpstreamError):
            world.decide(request_[0], request_[1], {"Container": "c1"})

    def test_a_create_with_a_session_container_to_share_asks_the_daemon_and_stops_when_it_is_silent(
        self, world: World
    ) -> None:
        world.lookup.down = True

        with pytest.raises(UpstreamError):
            world.host_config(VolumesFrom=["c1"])
        with pytest.raises(UpstreamError):
            world.host_config(NetworkMode="n1")


@pytest.mark.unit
class TestTheStartRecheck:
    """A bind source that has become a link to a hidden place after the create is caught when the container starts."""

    def test_a_container_whose_binds_are_still_fine_starts(self, world: World) -> None:
        world.lookup.add("container", "c2", container_document(Binds=[f"{world.workspace}:/w:ro"]))

        allowed(world.decide("POST", "/containers/c2/start"))

    def test_a_bind_that_now_resolves_into_a_hidden_place_is_refused_at_start(self, world: World) -> None:
        source = str(world.checkout / "escape")
        world.lookup.add("container", "c2", container_document(Binds=[f"{source}:/w"]))

        refused(
            world.decide("POST", "/containers/c2/start"),
            f"bind source {source} contains or lies inside the hidden location {world.home / '.aws'}",
        )

    def test_a_mount_that_now_resolves_into_a_hidden_place_is_refused_at_start(self, world: World) -> None:
        source = str(world.checkout / "escape")
        mounts = [{"Type": "bind", "Source": source, "Target": "/w"}]
        world.lookup.add("container", "c2", container_document(Mounts=mounts))

        refused(
            world.decide("POST", "/containers/c2/start"),
            f"bind source {source} contains or lies inside the hidden location {world.home / '.aws'}",
        )

    def test_a_link_inside_the_roots_that_stays_inside_is_allowed(self, world: World) -> None:
        (world.workspace / "inside").symlink_to(world.workspace / "src", target_is_directory=True)
        world.lookup.add("container", "c2", container_document(Binds=[f"{world.workspace / 'inside'}:/w"]))

        allowed(world.decide("POST", "/containers/c2/start"))

    def test_the_binds_are_read_from_the_container_the_daemon_holds_not_from_the_request(self, world: World) -> None:
        world.lookup.add("container", "c2", container_document())

        allowed(world.decide("POST", "/containers/c2/start", {"Binds": ["/:/x"]}))

    def test_a_container_that_is_not_the_sessions_is_refused_before_its_binds_are_read(self, world: World) -> None:
        refused(world.decide("POST", "/containers/other/start"), "container other does not belong to this session")

    def test_a_container_that_does_not_exist_is_left_to_the_daemon(self, world: World) -> None:
        allowed(world.decide("POST", "/containers/ghost/start"))

    def test_a_host_config_of_the_wrong_type_in_the_inspect_document_is_refused(self, world: World) -> None:
        world.lookup.add("container", "c2", {"Config": {"Labels": {LABEL: SESSION}}, "HostConfig": ["x"]})

        refused(world.decide("POST", "/containers/c2/start"), "field HostConfig is not allowed in the container")


@pytest.mark.unit
class TestTheFiltersOfAListCall:
    """A list or event call is restricted to the session: its label is added to ``filters``, whatever the agent sent."""

    PATHS: ClassVar[list[str]] = ["/containers/json", "/volumes", "/networks", "/events"]

    @staticmethod
    def filters(decision: Decision) -> dict[str, Any]:
        assert decision.query is not None
        pairs = [value for name, value in decision.query if name == "filters"]
        assert len(pairs) == 1
        parsed = json.loads(pairs[0])
        assert isinstance(parsed, dict)
        return parsed

    @pytest.mark.parametrize("path", PATHS)
    def test_a_call_with_no_filters_gets_the_label_filter(self, world: World, path: str) -> None:
        decision = allowed(world.decide("GET", path))

        assert decision.query == (("filters", json.dumps({"label": [f"{LABEL}={SESSION}"]}, separators=(",", ":"))),)

    @pytest.mark.parametrize("path", PATHS)
    def test_other_filters_and_other_parameters_are_kept(self, world: World, path: str) -> None:
        query = (("all", "1"), ("filters", '{"status": ["running"], "label": ["a=b"]}'), ("limit", "5"))

        decision = allowed(world.decide("GET", path, query=query))

        assert decision.query is not None
        assert decision.query[:2] == (("all", "1"), ("limit", "5"))
        assert self.filters(decision) == {"status": ["running"], "label": ["a=b", f"{LABEL}={SESSION}"]}

    def test_the_old_object_form_of_a_filter_is_read_as_the_list_of_its_enabled_names(self, world: World) -> None:
        query = (("filters", '{"label": {"a=b": true, "c": false}, "status": {"running": true}}'),)

        assert self.filters(allowed(world.decide("GET", "/containers/json", query=query))) == {
            "label": ["a=b", f"{LABEL}={SESSION}"],
            "status": ["running"],
        }

    def test_a_label_filter_of_another_session_is_kept_next_to_the_one_of_this_session(self, world: World) -> None:
        query = (("filters", json.dumps({"label": [f"{LABEL}={OTHER_SESSION}"]})),)

        result = self.filters(allowed(world.decide("GET", "/containers/json", query=query)))

        assert result == {"label": [f"{LABEL}={OTHER_SESSION}", f"{LABEL}={SESSION}"]}

    def test_an_empty_filters_parameter_counts_as_none_and_a_second_one_is_dropped(self, world: World) -> None:
        empty = allowed(world.decide("GET", "/volumes", query=(("filters", ""),)))
        twice = allowed(
            world.decide("GET", "/volumes", query=(("filters", '{"dangling": ["true"]}'), ("filters", '{"x": ["y"]}')))
        )

        assert self.filters(empty) == {"label": [f"{LABEL}={SESSION}"]}
        assert self.filters(twice) == {"dangling": ["true"], "label": [f"{LABEL}={SESSION}"]}

    @pytest.mark.parametrize(
        "raw", ["{", "not json", "[]", '"x"', "1", "null", '{"label": "a=b"}', '{"label": 1}', '{"a": null}']
    )
    def test_a_filters_parameter_that_is_not_an_object_of_lists_is_refused(self, world: World, raw: str) -> None:
        refused(
            world.decide("GET", "/containers/json", query=(("filters", raw),)),
            "the filters parameter is not valid JSON",
        )


@pytest.mark.unit
class TestImagesBuildsAndUpgrades:
    """Image, build and connection-upgrade rules that look at the query and the headers."""

    @pytest.mark.parametrize(
        "query",
        [
            (("fromImage", "busybox"), ("tag", "latest")),
            (("fromImage", "public.ecr.aws/x/y@sha256:0"),),
            (("platform", "linux/amd64"),),
        ],
    )
    def test_a_pull_is_allowed(self, world: World, query: tuple[tuple[str, str], ...]) -> None:
        allowed(world.decide("POST", "/images/create", query=query))

    @pytest.mark.parametrize("source", ["http://example.invalid/x.tar", "-", ""])
    def test_an_import_from_a_source_is_refused(self, world: World, source: str) -> None:
        refused(
            world.decide("POST", "/images/create", query=(("fromSrc", source), ("repo", "x"))),
            "importing an image from a URL is not allowed",
        )

    @pytest.mark.parametrize(
        "query",
        [
            (),
            (("t", "x"), ("dockerfile", "Dockerfile")),
            (("networkmode", "bridge"),),
            (("networkmode", "default"),),
            (("networkmode", "none"),),
            (("networkmode", ""),),
            (("networkmode", "container:c1"),),
            (("networkmode", "n1"),),
            (("extrahosts", "a:1.1.1.1"),),
        ],
    )
    def test_a_build_that_uses_the_context_it_is_sent_is_allowed(
        self, world: World, query: tuple[tuple[str, str], ...]
    ) -> None:
        allowed(world.decide("POST", "/build", query=query))

    @pytest.mark.parametrize(
        ("query", "reason"),
        [
            ((("remote", "https://example.invalid/repo.git"),), "a build context fetched by the daemon is not allowed"),
            ((("remote", ""),), "a build context fetched by the daemon is not allowed"),
            ((("networkmode", "host"),), "host network is not allowed in a build"),
            ((("extrahosts", "gw:host-gateway"),), "host-gateway extra hosts are not allowed in a build"),
            ((("extrahosts", "a:1.1.1.1,gw:HOST-gateway"),), "host-gateway extra hosts are not allowed in a build"),
            ((("t", "x"), ("extrahosts", "gw:Host-Gateway")), "host-gateway extra hosts are not allowed in a build"),
        ],
    )
    def test_a_build_that_would_reach_the_host_or_fetch_its_own_context_is_refused(
        self, world: World, query: tuple[tuple[str, str], ...], reason: str
    ) -> None:
        refused(world.decide("POST", "/build", query=query), reason)

    @pytest.mark.parametrize(
        ("value", "reason"),
        [
            ("container:other", "network mode container:other is not allowed"),
            ("container:plain", "network mode container:plain is not allowed"),
            ("container:ghost", "network mode container:ghost is not allowed"),
            ("nx", "network nx is not a session network"),
            ("ghost", "network ghost is not a session network"),
        ],
    )
    def test_a_build_may_join_only_a_container_or_a_network_of_the_session(
        self, served: Served, value: str, reason: str
    ) -> None:
        answer = served.call("POST", f"/build?networkmode={value}")

        assert answer.status == 403
        assert answer.message == f"[DOCKER_REFUSED] POST /build: {reason}"
        assert served.daemon.forwarded == []

    def test_the_network_mode_of_a_build_is_looked_up_once_for_the_name_it_gives(self, world: World) -> None:
        allowed(world.decide("POST", "/build", query=(("networkmode", "container:c1"),)))
        allowed(world.decide("POST", "/build", query=(("networkmode", "n1"),)))

        assert world.lookup.calls == [("container", "c1"), ("network", "n1")]

    @pytest.mark.parametrize(
        ("query", "field"),
        [
            ("securityopt=seccomp%3Dunconfined", "securityopt"),
            ("securityopt=no-new-privileges", "securityopt"),
            ("securityopt=&securityopt=seccomp%3Dunconfined", "securityopt"),
            ("cgroupparent=%2F", "cgroupparent"),
        ],
    )
    def test_a_build_may_not_set_a_security_option_or_a_cgroup_parent(
        self, served: Served, query: str, field: str
    ) -> None:
        answer = served.call("POST", f"/build?{query}")

        assert answer.status == 403
        assert answer.message == f"[DOCKER_REFUSED] POST /build: field {field} is not allowed in the build query"
        assert served.daemon.forwarded == []

    @pytest.mark.parametrize("query", ["cgroupparent=", "securityopt=", "t=x&dockerfile=Dockerfile"])
    def test_a_build_that_sets_no_security_option_or_cgroup_parent_is_forwarded_as_it_came(
        self, served: Served, query: str
    ) -> None:
        served.call("POST", f"/build?{query}")

        [seen] = served.daemon.forwarded
        assert seen.target == f"/build?{query}"

    @pytest.mark.parametrize("path", ["/grpc", "/session"])
    @pytest.mark.parametrize("value", ["h2c", "H2C"])
    def test_the_buildkit_transport_may_upgrade_to_h2c(self, world: World, path: str, value: str) -> None:
        assert allowed(world.decide("POST", path, headers={"upgrade": value})).upgrade == "h2c"

    @pytest.mark.parametrize("path", ["/grpc", "/session"])
    def test_the_buildkit_transport_without_an_upgrade_is_forwarded_plain(self, world: World, path: str) -> None:
        assert allowed(world.decide("POST", path)).upgrade is None

    @pytest.mark.parametrize("value", ["websocket", "tcp", "h2", "h2c, tcp"])
    def test_the_buildkit_transport_refuses_any_other_protocol(self, world: World, value: str) -> None:
        refused(world.decide("POST", "/grpc", headers={"upgrade": value}), "connection upgrade is not allowed here")

    def test_an_empty_upgrade_header_asks_for_nothing(self, world: World) -> None:
        assert allowed(world.decide("POST", "/grpc", headers={"upgrade": ""})).upgrade is None

    @pytest.mark.parametrize("path", ["/containers/c1/attach", "/exec/e1/start"])
    @pytest.mark.parametrize("value", ["tcp", "TCP"])
    def test_an_attach_and_an_exec_start_may_upgrade_to_a_raw_stream(self, world: World, path: str, value: str) -> None:
        assert allowed(world.decide("POST", path, {}, headers={"upgrade": value})).upgrade == "tcp"

    @pytest.mark.parametrize("path", ["/containers/c1/attach", "/exec/e1/start"])
    def test_an_attach_and_an_exec_start_refuse_the_buildkit_protocol(self, world: World, path: str) -> None:
        refused(world.decide("POST", path, {}, headers={"upgrade": "h2c"}), "connection upgrade is not allowed here")

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/containers/c1/json"),
            ("POST", "/containers/create"),
            ("POST", "/containers/c1/start"),
            ("GET", "/containers/json"),
            ("POST", "/images/create"),
            ("POST", "/build"),
            ("GET", "/_ping"),
            ("POST", "/volumes/create"),
        ],
    )
    @pytest.mark.parametrize("value", ["tcp", "h2c", "websocket"])
    def test_a_request_that_is_not_one_of_these_may_not_upgrade_at_all(
        self, world: World, method: str, path: str, value: str
    ) -> None:
        refused(world.decide(method, path, {}, headers={"upgrade": value}), "connection upgrade is not allowed here")
        assert world.lookup.calls == []


@pytest.mark.unit
class TestNamesTheProxyPassesOn:
    """A name that the proxy puts into a request of its own is a plain identifier, so it cannot add a header or a
    parameter."""

    SCOPED: ClassVar[list[tuple[str, str]]] = [
        ("GET", "/containers/{}/json"),
        ("POST", "/exec/{}/start"),
        ("GET", "/volumes/{}"),
        ("DELETE", "/networks/{}"),
        ("POST", "/networks/{}/connect"),
    ]

    @pytest.mark.parametrize(("method", "template"), SCOPED)
    @pytest.mark.parametrize(
        "ref",
        [
            "abc%0d%0aHost:x",
            "a%20b",
            "-leading",
            ".hidden",
            "_x",
            "a:b",
            "a@b",
            "x" * 256,
            "x" * 300,
            "caf\u00e9",
            "a;b",
        ],
    )
    def test_a_name_that_is_not_a_plain_identifier_is_refused_before_any_question_is_asked(
        self, world: World, method: str, template: str, ref: str
    ) -> None:
        decision = world.decide(method, template.format(ref), {})

        assert decision.reason == f"{sanitize(ref)} is not a valid identifier"
        assert world.lookup.calls == []

    @pytest.mark.parametrize("ref", ["a", "A1", "a_b.c-d", "0abc", "x" * 255])
    def test_a_plain_identifier_of_any_allowed_form_is_asked_about(self, world: World, ref: str) -> None:
        allowed(world.decide("GET", f"/containers/{ref}/json"))

        assert world.lookup.calls == [("container", ref)]

    @pytest.mark.parametrize("entry", ["abc%0d%0a:ro", "x" * 300, "-x", "a b"])
    def test_a_container_to_share_volumes_with_that_is_not_a_plain_name_is_refused_unasked(
        self, world: World, entry: str
    ) -> None:
        refused(
            world.host_config(VolumesFrom=[entry]),
            f"volumes from {sanitize(entry.partition(':')[0])} are not allowed outside the session",
        )
        assert world.lookup.calls == []

    @pytest.mark.parametrize("name", ["bad name", "x" * 300, "../v", "v1/x"])
    def test_a_volume_name_that_is_not_a_plain_name_is_a_path_not_a_volume(self, world: World, name: str) -> None:
        refused(world.host_config(Binds=[f"{name}:/d"]), f"bind source {sanitize(name)} is not an absolute path")
        assert world.lookup.calls == []

    def test_a_network_mode_that_is_not_a_plain_name_is_refused_unasked(self, world: World) -> None:
        refused(world.host_config(NetworkMode="a b"), "network a b is not a session network")
        refused(world.host_config(NetworkMode="x" * 300), f"network {'x' * 200} is not a session network")
        assert world.lookup.calls == []


@pytest.mark.unit
class TestTheBodiesTheRulesRead:
    """A body that cannot be inspected is refused, never forwarded."""

    @pytest.mark.parametrize(
        "raw", [b"", b"{", b"[]", b'"x"', b"null", b"1", b"\xff\xfe", b"{'Image': 'x'}", b'{"Image": "x"} tail']
    )
    def test_a_body_that_is_not_one_json_object_is_refused(self, world: World, raw: bytes) -> None:
        refused(world.decide("POST", "/containers/create", raw), "the request body is not valid JSON")

    def test_no_body_at_all_is_refused_for_a_rule_that_reads_one(self, world: World) -> None:
        refused(world.decide("POST", "/containers/create"), "the request body is not valid JSON")

    def test_a_body_over_the_limit_is_refused_and_one_at_the_limit_is_read(self, world: World) -> None:
        head = b'{"Image": "x", "Cmd": ["'
        tail = b'"]}'
        fill = DOCKER_PROXY_BODY_MAX_BYTES - len(head) - len(tail)

        allowed(world.decide("POST", "/containers/create", head + b"a" * fill + tail))
        refused(
            world.decide("POST", "/containers/create", head + b"a" * (fill + 1) + tail),
            "the request body is too large to inspect",
        )

    def test_a_body_over_the_limit_is_refused_by_a_patched_smaller_limit(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_BODY_MAX_BYTES", 20)

        refused(
            world.decide("POST", "/volumes/create", {"Name": "a-long-enough-name"}),
            "the request body is too large to inspect",
        )
        allowed(world.decide("POST", "/volumes/create", {"Name": "v"}))

    def test_a_body_nested_deeper_than_the_limit_is_refused_and_one_at_the_limit_is_read(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        depth = constants_module.DOCKER_PROXY_JSON_MAX_DEPTH

        def nested(levels: int) -> bytes:
            return b'{"Image": "x", "Cmd": ' + b"[" * levels + b"]" * levels + b"}"

        allowed(world.decide("POST", "/containers/create", nested(depth - 1)))
        refused(world.decide("POST", "/containers/create", nested(depth)), "the request body is not valid JSON")
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_JSON_MAX_DEPTH", 3)
        allowed(world.decide("POST", "/containers/create", nested(2)))
        refused(world.decide("POST", "/containers/create", nested(3)), "the request body is not valid JSON")

    def test_a_pathologically_deep_body_is_refused_without_exhausting_the_stack(self, world: World) -> None:
        refused(
            world.decide("POST", "/containers/create", b"[" * DOCKER_PROXY_BODY_MAX_BYTES),
            "the request body is not valid JSON",
        )
        refused(
            world.decide("POST", "/containers/create", b'{"a":' * (DOCKER_PROXY_BODY_MAX_BYTES // 5)),
            "the request body is not valid JSON",
        )

    def test_brackets_inside_strings_do_not_count_as_nesting_even_after_an_escaped_quote(self, world: World) -> None:
        brackets = "[" * 100
        body = {"Image": f'a"{brackets}', "Cmd": [f'x\\"{brackets}', "]" * 100], "Labels": {"k": "{" * 100}}

        allowed(world.decide("POST", "/containers/create", body))

    @pytest.mark.parametrize(
        ("path", "body", "reason"),
        [
            ("/containers/c1/exec", {"Cmd": ["id"], "Privileged": True}, "privileged mode is not allowed"),
            ("/containers/c1/update", {"Devices": [{"PathOnHost": "/dev/x"}]}, "devices are not allowed"),
            ("/containers/c1/update", {"DeviceCgroupRules": ["c 1:3 mr"]}, "devices are not allowed"),
            ("/containers/c1/update", {"DeviceRequests": [{"Count": 1}]}, "devices are not allowed"),
            ("/containers/c1/update", {"CgroupParent": "/x"}, "field CgroupParent is not allowed in the update body"),
            ("/volumes/create", {"Name": "v", "Driver": "nfs"}, "volume driver nfs is not allowed"),
            ("/volumes/create", {"Name": "v", "DriverOpts": {"type": "nfs"}}, "volume driver options are not allowed"),
            (
                "/volumes/create",
                {"Name": "v", "ClusterVolumeSpec": {"Group": "g"}},
                "field ClusterVolumeSpec is not allowed in the volume create body",
            ),
            ("/networks/create", {"Name": "n", "Driver": "host"}, "network driver host is not allowed"),
            ("/networks/create", {"Name": "n", "Driver": "overlay"}, "network driver overlay is not allowed"),
            ("/networks/create", {"Name": "n", "Driver": "macvlan"}, "network driver macvlan is not allowed"),
        ],
    )
    def test_a_body_that_asks_for_more_than_a_session_may_have_is_refused(
        self, world: World, path: str, body: dict[str, Any], reason: str
    ) -> None:
        refused(world.decide("POST", path, body), reason)

    @pytest.mark.parametrize(
        ("path", "body"),
        [
            ("/containers/c1/exec", {"Cmd": ["id"], "Privileged": False, "User": "root", "Env": ["A=1"], "Tty": True}),
            ("/containers/c1/update", {}),
            (
                "/containers/c1/update",
                {"Memory": 1, "CpuShares": 2, "RestartPolicy": {"Name": "no"}, "CgroupParent": ""},
            ),
            ("/containers/c1/update", {"Devices": [], "DeviceCgroupRules": None}),
            ("/volumes/create", {"Name": "v", "Driver": "local", "DriverOpts": {}, "ClusterVolumeSpec": None}),
            ("/volumes/create", {}),
            ("/networks/create", {"Name": "n", "Driver": "bridge", "IPAM": {"Config": [{"Subnet": "10.0.0.0/24"}]}}),
            ("/networks/create", {"Name": "n", "Driver": ""}),
            ("/networks/create", {"Name": "n"}),
        ],
    )
    def test_a_body_that_stays_within_what_a_session_may_have_is_allowed(
        self, world: World, path: str, body: dict[str, Any]
    ) -> None:
        allowed(world.decide("POST", path, body))


# ---------------------------------------------------------------------------------------------------------------------
# The server, against an in-process stand-in for the daemon
# ---------------------------------------------------------------------------------------------------------------------

#: The most a test waits on a socket or an event before it gives up; a passing test never waits this long.
PATIENCE = 10
#: How long a stand-in thread keeps running after its work, to show that the proxy waits for it.
LINGER = 0.3
CLIENT_MARK = "x-test-client"
VERSION_PREFIX = re.compile(r"^/v\d+\.\d+(?=/)")


@dataclass
class Seen:
    """One request as the stand-in daemon received it: its head, its body decoded and its body as it came."""

    method: str
    target: str
    headers: dict[str, str]
    body: bytes
    raw_body: bytes

    @property
    def path(self) -> str:
        return self.target.partition("?")[0]

    @property
    def query(self) -> dict[str, list[str]]:
        return urllib.parse.parse_qs(self.target.partition("?")[2])

    @property
    def forwarded(self) -> bool:
        """Whether the request came from the test's client through the proxy, not from the proxy itself."""
        return CLIENT_MARK in self.headers


Handler = Callable[[Seen, socket_module.socket], None]


def parse_chunked(raw: bytes) -> tuple[bytes, int] | None:
    """Return the payload of the chunked body at the start of *raw* and where it ends, or ``None`` if not whole."""
    body, index = b"", 0
    while True:
        end = raw.find(b"\r\n", index)
        if end < 0:
            return None
        size = int(raw[index:end].split(b";")[0], 16)
        if size == 0:
            stop = raw.find(b"\r\n\r\n", end)
            return None if stop < 0 else (body, stop + 4)
        if len(raw) < end + 2 + size + 2:
            return None
        body += raw[end + 2 : end + 2 + size]
        index = end + 2 + size + 2


def read_chunked(received: bytes, conn: socket_module.socket) -> tuple[bytes, bytes]:
    """Read a chunked body to its end (a trailer included): return the framing as it came and the payload."""
    raw = received
    while (parsed := parse_chunked(raw)) is None:
        data = conn.recv(65536)
        if not data:
            raise ConnectionError("the peer closed in the middle of a chunked body")
        raw += data
    return raw[: parsed[1]], parsed[0]


def read_head(conn: socket_module.socket) -> tuple[Seen, bytes] | None:
    """Read the head of a request from *conn*: the request without its body, and what followed the head so far. ``None``
    when the peer closes before it sends a head."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(65536)
        if not chunk:
            return None
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    method, target, _version = lines[0].split(" ", 2)
    headers = {name.lower(): value.strip() for name, _, value in (line.partition(":") for line in lines[1:])}
    return Seen(method, target, headers, b"", b""), rest


def read_body(seen: Seen, rest: bytes, conn: socket_module.socket) -> Seen:
    """Read the body that follows the head of *seen* (*rest* is what came after the head); the peer must not close
    before it is whole."""
    raw = body = b""
    if "content-length" in seen.headers:
        need = int(seen.headers["content-length"])
        while len(rest) < need:
            part = conn.recv(65536)
            if not part:
                raise ConnectionError("the peer closed in the middle of a body")
            rest += part
        raw = body = rest[:need]
    elif seen.headers.get("transfer-encoding") == "chunked":
        raw, body = read_chunked(rest, conn)
    return Seen(seen.method, seen.target, seen.headers, body, raw)


def response_head(status: int, length: int, content_type: str = "application/json") -> bytes:
    phrase = HTTPStatus(status).phrase
    lines = [f"HTTP/1.1 {status} {phrase}", f"Content-Type: {content_type}", f"Content-Length: {length}"]
    return ("\r\n".join([*lines, "Connection: close"]) + "\r\n\r\n").encode("ascii")


def answer_with(status: int, body: bytes = b"", content_type: str = "text/plain", **headers: str) -> Handler:
    """A handler that answers with *status* and *body* (and extra *headers*) and closes."""

    def handle(_seen: Seen, conn: socket_module.socket) -> None:
        head = response_head(status, len(body), content_type)
        extra = "".join(f"{name.replace('_', '-')}: {value}\r\n" for name, value in headers.items()).encode("ascii")
        conn.sendall(head.replace(b"\r\n\r\n", b"\r\n" + extra + b"\r\n", 1) if extra else head)
        conn.sendall(body)

    return handle


def reply(status: int, payload: object = None) -> Handler:
    """A handler that answers with the JSON *payload* (no body when ``None``)."""
    return answer_with(status, b"" if payload is None else json.dumps(payload).encode("utf-8"), "application/json")


def chunk(data: bytes) -> bytes:
    return f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n"


def streaming(gate: threading.Event) -> Handler:
    """A handler that sends one chunk, waits for *gate*, then sends a second chunk and ends the body."""

    def handle(_seen: Seen, conn: socket_module.socket) -> None:
        conn.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
            + chunk(b"one")
        )
        gate.wait(PATIENCE)
        conn.sendall(chunk(b"two") + b"0\r\n\r\n")

    return handle


def hijacking(received: list[bytes], protocol: str = "tcp", *, end: threading.Event | None = None) -> Handler:
    """A handler that switches to a raw stream: ``ready``, then each byte it reads in upper case, then ``bye`` once the
    client has ended its side (or, when *end* is given, once the first echo is sent and *end* is set)."""

    def handle(_seen: Seen, conn: socket_module.socket) -> None:
        conn.sendall(
            f"HTTP/1.1 101 UPGRADED\r\nConnection: Upgrade\r\nUpgrade: {protocol}\r\n\r\nready".encode("ascii")
        )
        data = b""
        while part := conn.recv(4096):
            data += part
            conn.sendall(part.upper())
            if end is not None:
                end.wait(PATIENCE)
                break
        received.append(data)
        conn.sendall(b"bye")

    return handle


StreamHandler = Callable[[Seen, socket_module.socket, bytes], None]


def counting(progress: threading.Event, threshold: int) -> StreamHandler:
    """A handler that gets the connection as soon as the head is read: it sets *progress* once *threshold* bytes of the
    body came, reads the rest up to the end of a chunked body and answers."""

    def handle(seen: Seen, conn: socket_module.socket, rest: bytes) -> None:
        received = rest
        while len(received) < threshold:
            part = conn.recv(65536)
            if not part:
                return
            received += part
        progress.set()
        tail = received[-16:]
        while not tail.endswith(b"0\r\n\r\n"):
            part = conn.recv(65536)
            if not part:
                return
            tail = (tail + part)[-16:]
        reply(200, {"stream": "done"})(seen, conn)

    return handle


class FakeDaemon:
    """The Docker daemon, in the test process: a threaded server on a Unix socket that records every request and
    answers from ``routes`` (keyed by method and path) or, for any other request, from ``default``. A request that
    ``streams`` names is handed over as soon as its head is read, so a test sees the body arrive piece by piece."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.seen: list[Seen] = []
        self.routes: dict[tuple[str, str], Handler] = {}
        self.streams: dict[tuple[str, str], StreamHandler] = {}
        self.default: Handler = reply(404, {"message": "page not found"})
        self.release = threading.Event()
        self.arrived = threading.Event()
        self._closing = threading.Event()
        self._listener = socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM)
        self._listener.bind(str(path))
        self._listener.listen(16)
        self._threads: list[threading.Thread] = []
        self._acceptor = threading.Thread(target=self._accept, name="fake-daemon", daemon=True)
        self._acceptor.start()

    @property
    def forwarded(self) -> list[Seen]:
        return [seen for seen in self.seen if seen.forwarded]

    def _accept(self) -> None:
        while not self._closing.is_set():
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            thread = threading.Thread(target=self._serve, args=(conn,), name="fake-daemon-connection", daemon=True)
            self._threads.append(thread)
            thread.start()

    def _serve(self, conn: socket_module.socket) -> None:
        with conn:
            conn.settimeout(PATIENCE)
            try:
                head = read_head(conn)
                if head is None:
                    return
                seen, rest = head
                versionless = VERSION_PREFIX.sub("", seen.path)
                if (stream := self.streams.get((seen.method, versionless))) is not None:
                    self.seen.append(seen)
                    stream(seen, conn, rest)
                    return
                seen = read_body(seen, rest, conn)
                self.seen.append(seen)
                self.routes.get((seen.method, versionless), self.default)(seen, conn)
            except OSError:
                return

    def hang(self) -> Handler:
        """A handler that reads the request, says so in ``arrived`` and then says nothing until the daemon is closed."""

        def handle(_seen: Seen, _conn: socket_module.socket) -> None:
            self.arrived.set()
            self.release.wait(PATIENCE)

        return handle

    def close(self) -> None:
        self._closing.set()
        self.release.set()
        with socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM) as waker:
            with contextlib.suppress(OSError):
                waker.connect(str(self.path))
        self._acceptor.join(PATIENCE)
        self._listener.close()
        self.path.unlink(missing_ok=True)
        for thread in self._threads:
            thread.join(PATIENCE)


@dataclass
class Answer:
    status: int
    headers: dict[str, str]
    body: bytes
    raw: bytes

    def json(self) -> Any:
        return json.loads(self.body)

    @property
    def message(self) -> str:
        return str(self.json()["message"])


def parse_answer(raw: bytes) -> Answer:
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    headers = {name.lower(): value.strip() for name, _, value in (line.partition(":") for line in lines[1:])}
    return Answer(int(lines[0].split(" ")[1]), headers, body, raw)


def build_request(
    method: str,
    target: str,
    body: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    *,
    chunks: Sequence[bytes] | None = None,
    version: str = "HTTP/1.1",
) -> bytes:
    """The bytes of a request: a ``Host`` and the test mark unless *headers* give their own, a ``Content-Length`` for
    *body*, or the chunked framing of *chunks*."""
    given = dict(headers or {})
    lines = [f"{method} {target} {version}"]
    lines += [f"{name}: {value}" for name, value in given.items()]
    if "Host" not in given and version == "HTTP/1.1":
        lines.append("Host: docker")
    lines.append(f"{CLIENT_MARK}: 1")
    payload = b""
    if chunks is not None:
        lines.append("Transfer-Encoding: chunked")
        payload = b"".join(chunk(part) for part in chunks) + b"0\r\n\r\n"
    elif body is not None:
        lines.append(f"Content-Length: {len(body)}")
        payload = body
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + payload


def connect(path: Path) -> socket_module.socket:
    client = socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM)
    client.settimeout(PATIENCE)
    try:
        client.connect(str(path))
    except OSError:
        client.close()
        raise
    return client


def read_all(client: socket_module.socket) -> bytes:
    """Read to the end of the stream; a reset after some data ends the stream like an end does."""
    received = b""
    try:
        while data := client.recv(65536):
            received += data
    except ConnectionResetError:
        pass
    return received


def talk(path: Path, payload: bytes, *, half_close: bool = False) -> bytes:
    """Send *payload* to the socket at *path* and return everything that comes back until the peer closes."""
    with connect(path) as client:
        with contextlib.suppress(BrokenPipeError):
            client.sendall(payload)
        if half_close:
            client.shutdown(socket_module.SHUT_WR)
        return read_all(client)


def read_until(client: socket_module.socket, marker: bytes) -> bytes:
    received = b""
    while marker not in received:
        data = client.recv(65536)
        assert data, f"the stream ended before {marker!r}"
        received += data
    return received


INSPECT_PATHS = {
    "container": "/containers/{}/json",
    "exec": "/exec/{}/json",
    "volume": "/volumes/{}",
    "network": "/networks/{}",
}


def seed(daemon: FakeDaemon, lookup: FakeLookup) -> None:
    """Make the stand-in daemon hold the objects of *lookup*, and no other."""
    for (kind, ref), document in lookup.documents.items():
        daemon.routes[("GET", INSPECT_PATHS[kind].format(ref))] = reply(200, document)
    daemon.routes[("GET", "/containers/json")] = reply(200, lookup.summaries)
    daemon.routes[("GET", "/networks")] = reply(200, [])
    daemon.routes[("GET", "/volumes")] = reply(200, {"Volumes": [], "Warnings": None})


def proxy_threads() -> list[threading.Thread]:
    return [
        thread
        for thread in threading.enumerate()
        if thread.name.startswith(constants_module.DOCKER_PROXY_THREAD_NAME) and thread.is_alive()
    ]


@dataclass
class Served:
    """A proxy for ``SESSION`` in front of the stand-in daemon, and the world it was built for."""

    world: World
    daemon: FakeDaemon
    proxy: DockerProxy

    @property
    def socket(self) -> Path:
        return self.proxy.socket

    def call(self, method: str, target: str, body: object = None, headers: Mapping[str, str] | None = None) -> Answer:
        return call(self.socket, method, target, body, headers)

    def warnings(self, caplog: pytest.LogCaptureFixture) -> list[str]:
        return warnings_of(caplog)


def call(
    socket_file: Path, method: str, target: str, body: object = None, headers: Mapping[str, str] | None = None
) -> Answer:
    """Send one request to the proxy at *socket_file* (a body that is not bytes goes as JSON) and parse the answer."""
    payload = body if body is None or isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    return parse_answer(talk(socket_file, build_request(method, target, payload, headers)))


def warnings_of(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The WARNING lines the proxy logged: its refusals and its unavailable lines."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == docker_proxy.__name__ and record.levelno == logging.WARNING
    ]


def serve(world: World, daemon: FakeDaemon, session: str, name: str) -> DockerProxy:
    proxy = DockerProxy(
        isolated_state_home() / name / "docker.sock", session=session, mounts=world.policy, upstream=daemon.path
    )
    proxy.start()
    return proxy


@pytest.fixture
def daemon(world: World) -> Iterator[FakeDaemon]:
    stand_in = FakeDaemon(isolated_state_home() / "daemon.sock")
    seed(stand_in, world.lookup)
    yield stand_in
    stand_in.close()


@pytest.fixture
def served(world: World, daemon: FakeDaemon, caplog: pytest.LogCaptureFixture) -> Iterator[Served]:
    caplog.set_level(logging.INFO, logger=docker_proxy.__name__)
    proxy = serve(world, daemon, SESSION, "px")
    yield Served(world, daemon, proxy)
    proxy.stop()


def refused_requests(world: World) -> list[tuple[str, str, object, str]]:
    """Requests the proxy must refuse, each with the exact reason the agent is told."""
    ssh, aws = world.home / ".ssh", world.home / ".aws"
    create = "/containers/create"
    outside = "bind source /etc is outside the allowed mount roots"
    unlisted = "this endpoint is not allowed for agent sessions"
    return [
        ("POST", create, {"Image": "x", "HostConfig": {"Privileged": True}}, "privileged mode is not allowed"),
        (
            "POST",
            create,
            {"Image": "x", "HostConfig": {"CapAdd": ["SYS_ADMIN"]}},
            "capability SYS_ADMIN is not allowed",
        ),
        ("POST", create, {"Image": "x", "HostConfig": {"NetworkMode": "host"}}, "host network is not allowed"),
        ("POST", create, {"Image": "x", "HostConfig": {"PidMode": "host"}}, "host pid namespace is not allowed"),
        (
            "POST",
            create,
            {"Image": "x", "HostConfig": {"Binds": [f"{ssh}:/x"]}},
            f"bind source {ssh} contains or lies inside the hidden location {ssh}",
        ),
        (
            "POST",
            create,
            {"Image": "x", "HostConfig": {"Binds": ["/:/host"]}},
            f"bind source / contains or lies inside the hidden location {aws}",
        ),
        (
            "POST",
            create,
            {"Image": "x", "HostConfig": {"Mounts": [{"Type": "bind", "Source": "/etc", "Target": "/e"}]}},
            outside,
        ),
        (
            "POST",
            create,
            {"Image": "x", "HostConfig": {"Devices": [{"PathOnHost": "/dev/sda"}]}},
            "devices are not allowed",
        ),
        (
            "POST",
            create,
            {"Image": "x", "HostConfig": {"SecurityOpt": ["seccomp=unconfined"]}},
            "security option seccomp=unconfined is not allowed",
        ),
        (
            "POST",
            create,
            {"Image": "x", "HostConfig": {"VolumesFrom": ["other"]}},
            "volumes from other are not allowed outside the session",
        ),
        (
            "POST",
            create,
            {"Image": "x", "HostConfig": {"FutureField": 1}},
            "HostConfig field FutureField is not allowed",
        ),
        (
            "POST",
            create,
            {"Image": "x", "hostconfig": {"Privileged": True}},
            "field hostconfig is not allowed in the container create body",
        ),
        (
            "POST",
            create,
            {"Image": "x", "HostConfig": {"Binds": ["vx:/d"]}},
            "volume vx is not a session volume; create it first with docker volume create",
        ),
        ("POST", "/images/busybox/push", {}, "image push is not allowed"),
        ("POST", "/auth", {"username": "u"}, "registry login is not allowed"),
        ("POST", "/plugins/pull", {}, unlisted),
        ("POST", "/swarm/init", {}, unlisted),
        ("POST", "/commit", {}, unlisted),
        (
            "POST",
            "/build?remote=https://example.invalid/x.git",
            {},
            "a build context fetched by the daemon is not allowed",
        ),
        ("POST", "/containers/other/stop", {}, "container other does not belong to this session"),
        ("POST", "/containers/plain/kill", {}, "container plain does not belong to this session"),
        ("DELETE", "/containers/other", None, "container other does not belong to this session"),
        ("POST", "/containers/other/exec", {"Cmd": ["id"]}, "container other does not belong to this session"),
        ("GET", "/exec/e2/json", None, "exec instance e2 does not belong to this session"),
        ("DELETE", "/volumes/vx", None, "volume vx does not belong to this session"),
        ("GET", "/networks/nx", None, "network nx does not belong to this session"),
        (
            "POST",
            "/networks/n1/connect",
            {"Container": "other"},
            "container other does not belong to this session",
        ),
        ("POST", "/volumes/create", {"Name": "v", "Driver": "nfs"}, "volume driver nfs is not allowed"),
        ("POST", "/networks/create", {"Name": "n", "Driver": "host"}, "network driver host is not allowed"),
        (
            "POST",
            "/containers/escaper/start",
            None,
            f"bind source {world.checkout / 'escape'} contains or lies inside the hidden location {aws}",
        ),
    ]


REFUSED_COUNT = 30


@pytest.mark.unit
class TestRefusedRequestsNeverReachTheDaemon:
    """Every request that a rule refuses is answered with a 403 that says why, logged, and never forwarded."""

    def test_the_table_has_the_rows_the_tests_below_are_numbered_for(self, world: World) -> None:
        assert len(refused_requests(world)) == REFUSED_COUNT

    @pytest.mark.parametrize("prefix", ["", "/v1.24", "/v1.57"])
    @pytest.mark.parametrize("index", range(REFUSED_COUNT))
    def test_a_refusal_is_a_403_with_its_line_in_the_body_and_in_the_log(
        self, served: Served, caplog: pytest.LogCaptureFixture, prefix: str, index: int
    ) -> None:
        method, path, body, reason = refused_requests(served.world)[index]
        target = prefix + path

        answer = served.call(method, target, body)

        line = f"[DOCKER_REFUSED] {method} {prefix}{path.partition('?')[0]}: {reason}"
        assert answer.status == 403
        assert answer.headers["content-type"] == "application/json"
        assert int(answer.headers["content-length"]) == len(answer.body)
        assert answer.json() == {"message": line}
        assert line in served.warnings(caplog)
        assert served.daemon.forwarded == []
        assert [seen for seen in served.daemon.seen if seen.method != "GET"] == []

    def test_a_refusal_is_the_status_line_of_a_forbidden_answer(self, served: Served) -> None:
        raw = talk(served.socket, build_request("POST", "/auth", b"{}"))

        assert raw.startswith(b"HTTP/1.1 403 Forbidden\r\n")
        assert b"Connection: close\r\n" in raw

    def test_a_refused_request_may_carry_a_body_up_to_the_drain_size_and_still_gets_its_answer(
        self, served: Served, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_REFUSAL_DRAIN_BYTES", 4096)

        answer = served.call("POST", "/images/busybox/push", b"x" * 4096)

        assert answer.status == 403
        assert answer.message == "[DOCKER_REFUSED] POST /images/busybox/push: image push is not allowed"

    def test_the_proxy_waits_for_the_small_body_of_a_refused_request_before_it_answers(
        self, served: Served, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_REFUSAL_DRAIN_BYTES", 4096)
        request = build_request("POST", "/images/busybox/push", b"x" * 100)
        head, body = request[:-100], request[-100:]

        with connect(served.socket) as client:
            client.sendall(head)
            client.settimeout(0.3)
            with pytest.raises(TimeoutError):
                client.recv(1)
            client.settimeout(PATIENCE)
            client.sendall(body)
            answer = parse_answer(read_all(client))

        assert (answer.status, answer.message) == (
            403,
            "[DOCKER_REFUSED] POST /images/busybox/push: image push is not allowed",
        )

    def test_a_refused_request_with_more_body_than_the_drain_size_is_still_refused_and_the_proxy_goes_on(
        self, served: Served, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_REFUSAL_DRAIN_BYTES", 16)

        talk(served.socket, build_request("POST", "/images/busybox/push", b"x" * 64))

        assert "[DOCKER_REFUSED] POST /images/busybox/push: image push is not allowed" in served.warnings(caplog)
        assert served.call("GET", "/_ping").status == 404
        assert served.daemon.forwarded[-1].path == "/_ping"

    def test_a_body_too_large_to_inspect_is_refused_unread_and_never_forwarded(
        self, served: Served, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_BODY_MAX_BYTES", 100)
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_REFUSAL_DRAIN_BYTES", 4096)

        answer = served.call("POST", "/containers/create", b"{" + b" " * 200 + b"}")

        assert answer.status == 403
        assert answer.message == "[DOCKER_REFUSED] POST /containers/create: the request body is too large to inspect"
        assert served.daemon.forwarded == []

    def test_a_chunked_body_over_the_limit_is_refused_and_never_forwarded(
        self, served: Served, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_BODY_MAX_BYTES", 10)

        talk(served.socket, build_request("POST", "/containers/create", chunks=[b"{" + b" " * 8, b" " * 8 + b"}"]))

        line = "[DOCKER_REFUSED] POST /containers/create: the request body is too large to inspect"
        assert line in served.warnings(caplog)
        assert served.daemon.forwarded == []

    @pytest.mark.parametrize(
        "framing",
        [
            {"Content-Length": "4", "Transfer-Encoding": "chunked"},
            {"Transfer-Encoding": "gzip, chunked"},
            {"Transfer-Encoding": "identity"},
            {"Content-Length": "+4"},
            {"Content-Length": "-1"},
            {"Content-Length": "4 4"},
            {"Content-Length": "0x10"},
            {"Content-Length": "\u00b2"},
            {"Content-Length": ""},
        ],
    )
    def test_framing_that_two_parsers_could_read_differently_is_refused(
        self, served: Served, framing: dict[str, str]
    ) -> None:
        head = "POST /containers/create HTTP/1.1\r\nHost: docker\r\n" + "".join(
            f"{k}: {v}\r\n" for k, v in framing.items()
        )

        answer = parse_answer(talk(served.socket, (head + "\r\n").encode("latin-1") + b"abcd"))

        assert answer.status == 403
        assert answer.message == "[DOCKER_REFUSED] POST /containers/create: conflicting message framing"
        assert served.daemon.forwarded == []

    @pytest.mark.parametrize(
        "lines",
        [
            ["Content-Length: 4", "Content-Length: 4"],
            ["Content-Length: 4", "content-length: 4"],
            ["Transfer-Encoding: chunked", "Transfer-Encoding: chunked"],
        ],
    )
    def test_a_repeated_framing_header_is_refused_even_when_the_values_agree(
        self, served: Served, lines: list[str]
    ) -> None:
        head = "POST /containers/create HTTP/1.1\r\nHost: docker\r\n" + "".join(f"{line}\r\n" for line in lines)

        answer = parse_answer(talk(served.socket, (head + "\r\n").encode("latin-1") + b"abcd"))

        assert answer.message == "[DOCKER_REFUSED] POST /containers/create: conflicting message framing"

    @pytest.mark.parametrize(
        "path",
        ["//containers/json", "/containers//json", "/containers/../info", "/containers/%2e%2e/info", "/%2fversion"],
    )
    def test_a_path_that_is_not_canonical_is_refused_before_any_rule_reads_it(self, served: Served, path: str) -> None:
        answer = served.call("GET", path)

        assert answer.status == 403
        assert answer.message == f"[DOCKER_REFUSED] GET {path}: the path is not canonical"
        assert served.daemon.seen == []

    def test_what_an_agent_wrote_into_the_path_is_sanitized_and_bounded_in_the_line(
        self, served: Served, caplog: pytest.LogCaptureFixture
    ) -> None:
        long_path = "/" + "a" * (DOCKER_PROXY_LOGGED_PATH_MAX_CHARS + 100)

        raw = talk(served.socket, b"GET /\x1b[31mred\x07 HTTP/1.1\r\nHost: docker\r\n\r\n")
        long = served.call("GET", long_path)

        assert b"\x1b" not in raw and b"\x07" not in raw
        assert (
            parse_answer(raw).message
            == "[DOCKER_REFUSED] GET /?[31mred?: this endpoint is not allowed for agent sessions"
        )
        assert long.message == (
            f"[DOCKER_REFUSED] GET {long_path[:DOCKER_PROXY_LOGGED_PATH_MAX_CHARS]}: "
            "this endpoint is not allowed for agent sessions"
        )
        assert all("\x1b" not in line and "\x07" not in line for line in served.warnings(caplog))


LOOKALIKE = (
    "name {name} could be read as the start of an object id; use a name with a character other than 0 to 9 and a to f"
)
HEX_63 = "0123456789abcdef" * 3 + "0123456789abcde"
HEX_64 = "0123456789abcdef" * 4


@pytest.mark.unit
class TestNamesThatCouldShadowAnId:
    """The daemon reads a short lower case hex name as the start of an object id, so such a name is never made."""

    @pytest.mark.parametrize(
        ("method", "target", "body", "name"),
        [
            ("POST", "/containers/create?name=ab12", {"Image": "busybox"}, "ab12"),
            ("POST", "/containers/create?name=deadbeef", {"Image": "busybox"}, "deadbeef"),
            ("POST", "/containers/create?name=0", {"Image": "busybox"}, "0"),
            ("POST", "/containers/create?name=db", {"Image": "busybox"}, "db"),
            ("POST", "/containers/create?name=%2Fab12", {"Image": "busybox"}, "/ab12"),
            ("POST", f"/containers/create?name={HEX_63}", {"Image": "busybox"}, HEX_63),
            ("POST", "/containers/c1/rename?name=ab12", None, "ab12"),
            ("POST", "/networks/create", {"Name": "ab12"}, "ab12"),
            ("POST", "/containers/create?name=web&name=ab12", {"Image": "busybox"}, "ab12"),
            ("POST", "/containers/create?name=ab12&name=web", {"Image": "busybox"}, "ab12"),
        ],
        ids=[
            "create-ab12",
            "create-deadbeef",
            "create-0",
            "create-db",
            "create-leading-slash",
            "create-63-digits",
            "rename",
            "network-create",
            "create-second-name-pair",
            "create-first-name-pair",
        ],
    )
    def test_a_name_that_could_start_an_id_is_refused_with_its_reason_and_never_forwarded(
        self, served: Served, method: str, target: str, body: object, name: str
    ) -> None:
        answer = served.call(method, target, body)

        reason = LOOKALIKE.format(name=name)
        assert answer.status == 403
        assert answer.message == f"[DOCKER_REFUSED] {method} {target.partition('?')[0]}: {reason}"
        assert served.daemon.forwarded == []

    @pytest.mark.parametrize(
        ("method", "target", "body"),
        [
            ("POST", f"/containers/create?name={HEX_64}", {"Image": "busybox"}),
            ("POST", "/containers/create?name=AB12", {"Image": "busybox"}),
            ("POST", "/containers/create?name=ab12-1", {"Image": "busybox"}),
            ("POST", "/containers/create?name=web_1", {"Image": "busybox"}),
            ("POST", "/containers/create?name=g1", {"Image": "busybox"}),
            ("POST", "/containers/create?name=proj-db-1", {"Image": "busybox"}),
            ("POST", "/containers/c1/rename?name=3f4a5b6c7d8e_proj-db-1", None),
            ("POST", "/containers/create?name=", {"Image": "busybox"}),
        ],
    )
    def test_any_other_name_is_forwarded_with_its_query_as_it_was_received(
        self, served: Served, method: str, target: str, body: object
    ) -> None:
        served.call(method, target, body)

        [seen] = served.daemon.forwarded
        assert seen.target == target

    @pytest.mark.parametrize(("path", "name"), [("/networks/create", "devbench-net"), ("/volumes/create", "ab12")])
    def test_a_network_name_of_another_form_and_any_volume_name_is_forwarded(
        self, served: Served, path: str, name: str
    ) -> None:
        served.call("POST", path, {"Name": name})

        [seen] = served.daemon.forwarded
        assert json.loads(seen.body)["Name"] == name

    @pytest.mark.parametrize(
        ("method", "path", "query"),
        [
            ("POST", "/containers/create", (("name", "web"), ("platform", "linux/amd64"))),
            ("POST", "/containers/create", (("name", HEX_64),)),
            ("POST", "/containers/create", ()),
            ("POST", "/containers/c1/rename", (("name", "web"),)),
        ],
    )
    def test_an_allowed_name_leaves_the_query_to_be_forwarded_exactly_as_it_came(
        self, world: World, method: str, path: str, query: tuple[tuple[str, str], ...]
    ) -> None:
        assert allowed(world.decide(method, path, {"Image": "busybox"}, query=query)).query is None

    def test_a_volume_name_is_not_resolved_by_prefix_so_it_may_be_any_name(self, world: World) -> None:
        allowed(world.decide("POST", "/volumes/create", {"Name": "ab12"}))

    def test_a_rename_of_a_container_outside_the_session_is_refused_before_the_name_is_looked_at(
        self, world: World
    ) -> None:
        refused(
            world.decide("POST", "/containers/other/rename", query=(("name", "ab12"),)),
            "container other does not belong to this session",
        )

    def test_a_name_that_is_not_text_is_left_to_the_daemon_to_refuse(self, world: World) -> None:
        allowed(world.decide("POST", "/networks/create", {"Name": 5}))
        allowed(world.decide("POST", "/networks/create", {}))


FORM = "application/x-www-form-urlencoded"
FORM_REFUSAL = "a Content-Type that the daemon could read as a form is not allowed, as a form is read before the query"
RENAME = "/containers/c1/rename?name=web2"
RENAME_BODY = b"name=ab12"


def form_row(
    label: str,
    content_type: str,
    *,
    header: str = "Content-Type",
    method: str = "POST",
    target: str = RENAME,
    body: bytes | None = RENAME_BODY,
    chunks: list[bytes] | None = None,
) -> Any:
    return pytest.param(method, target, {header: content_type}, body, chunks, id=label)


@pytest.mark.unit
class TestARequestThatTheDaemonCouldReadAsAFormIsRefused:
    """The daemon takes the values of a form body before those of the query, so a request that it could read as a form
    is refused on every route, before any rule reads the query that the form would override."""

    @pytest.mark.parametrize(
        ("method", "target", "headers", "body", "chunks"),
        [
            form_row("urlencoded", FORM),
            form_row("upper-case-type", "Application/X-WWW-Form-Urlencoded; charset=utf-8"),
            form_row("parameter-without-a-value", f"{FORM}; x"),
            form_row("space-before-the-semicolon", f"{FORM} ; charset=utf-8"),
            form_row("trailing-semicolon", f"{FORM};"),
            form_row("multipart", "multipart/form-data; boundary=x"),
            form_row("upper-case-multipart", "MULTIPART/FORM-DATA; boundary=x"),
            form_row("lower-case-header-name", FORM, header="content-type"),
            form_row("upper-case-header-name", FORM, header="CONTENT-TYPE"),
            form_row("dotted-capital-i-in-the-type", "appl\xc4\xb0cation/x-www-form-urlencoded"),
            form_row("no-break-space-after-the-type", f"{FORM}\xc2\xa0"),
            form_row("any-non-ascii-value", "application/json; x=\xc3\xa9"),
            form_row("blanks-before-and-after-the-type", f"  \t{FORM}\t "),
            form_row(
                "build-remote",
                FORM,
                target="/build",
                body=b"remote=https%3A%2F%2Fexample.invalid%2Frepo.git",
            ),
            form_row("build-host-network", FORM, target="/build?networkmode=bridge", body=b"networkmode=host"),
            form_row(
                "build-container-network",
                FORM,
                target="/build?networkmode=bridge",
                body=b"networkmode=container%3Aab12",
            ),
            form_row("build-host-gateway", FORM, target="/build", body=b"extrahosts=x%3Ahost-gateway"),
            form_row(
                "build-multipart",
                "multipart/form-data; boundary=x",
                target="/build",
                body=b'--x\r\nContent-Disposition: form-data; name="remote"\r\n\r\nhttps://example.invalid/r.git\r\n--x--\r\n',
            ),
            form_row(
                "image-create",
                FORM,
                target="/images/create?fromImage=busybox",
                body=b"fromSrc=http%3A%2F%2Fexample.invalid%2Fx.tar",
            ),
            form_row("container-create", FORM, target="/containers/create", body=b'{"Image": "busybox"}'),
            form_row("get-without-a-body", FORM, method="GET", target="/containers/json", body=None),
            form_row("archive-upload", FORM, method="PUT", target="/containers/c1/archive?path=/x", body=b"data"),
            form_row("chunked-rename", FORM, body=None, chunks=[b"name=", b"ab12"]),
        ],
    )
    def test_it_is_answered_403_with_its_reason_and_never_forwarded(
        self,
        served: Served,
        method: str,
        target: str,
        headers: dict[str, str],
        body: bytes | None,
        chunks: list[bytes] | None,
    ) -> None:
        answer = parse_answer(talk(served.socket, build_request(method, target, body, headers, chunks=chunks)))

        assert answer.status == 403
        assert answer.message == f"[DOCKER_REFUSED] {method} {target.partition('?')[0]}: {FORM_REFUSAL}"
        assert served.daemon.forwarded == []

    @pytest.mark.parametrize(
        ("first", "second"),
        [
            (("Content-Type", "application/json"), ("Content-Type", FORM)),
            (("Content-Type", FORM), ("Content-Type", "application/json")),
            (("content-type", "application/json"), ("CONTENT-TYPE", FORM)),
            (("CONTENT-TYPE", FORM), ("content-type", "application/json")),
        ],
    )
    def test_a_form_type_in_any_of_two_content_type_headers_is_refused(
        self, served: Served, first: tuple[str, str], second: tuple[str, str]
    ) -> None:
        lines = [f"POST {RENAME} HTTP/1.1", "Host: docker", f"{first[0]}: {first[1]}", f"{second[0]}: {second[1]}"]
        lines += [f"{CLIENT_MARK}: 1", f"Content-Length: {len(RENAME_BODY)}"]
        payload = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + RENAME_BODY

        answer = parse_answer(talk(served.socket, payload))

        assert answer.status == 403
        assert answer.message == f"[DOCKER_REFUSED] POST /containers/c1/rename: {FORM_REFUSAL}"
        assert served.daemon.forwarded == []

    @pytest.mark.parametrize(
        ("method", "target", "content_type", "body"),
        [
            ("POST", "/containers/create", "application/json", b'{"Image": "busybox"}'),
            ("POST", "/containers/c1/exec", "application/json; charset=utf-8", b'{"Cmd": ["ls"]}'),
            ("POST", "/build?t=x", "application/x-tar", b"Dockerfile".ljust(512, b"\0") + b"\0" * 1024),
            ("POST", RENAME, "text/plain", RENAME_BODY),
            ("POST", RENAME, "application/octet-stream", RENAME_BODY),
            ("POST", RENAME, None, RENAME_BODY),
        ],
        ids=["create", "exec-create-with-charset", "build-tar", "rename-text", "rename-octet-stream", "rename-no-type"],
    )
    def test_any_other_content_type_is_forwarded_as_it_was_sent(
        self, served: Served, method: str, target: str, content_type: str | None, body: bytes
    ) -> None:
        headers = {} if content_type is None else {"Content-Type": content_type}

        served.call(method, target, body, headers)

        [seen] = served.daemon.forwarded
        assert seen.headers.get("content-type") == content_type


OPERATOR_ID = "9f3c" * 16
OPERATOR_PREFIX = "9f3c71"
SESSION_ID = "5e1a" * 16
ABSENT = object()


def endpoint_request(route: str, network_id: object) -> tuple[str, dict[str, Any]]:
    """A container create or a network connect whose endpoint object gives *network_id* (``ABSENT``: no such key)."""
    endpoint = {} if network_id is ABSENT else {"NetworkID": network_id}
    if route == "create":
        body = {"Image": "busybox", "NetworkingConfig": {"EndpointsConfig": {"n1": endpoint}}}
        return "/containers/create", body
    return "/networks/n1/connect", {"Container": "c1", "EndpointConfig": endpoint}


@pytest.mark.unit
class TestTheNetworkThatAnEndpointObjectNames:
    """The daemon prefers the ``NetworkID`` of an endpoint object to the network it was filed under, so that network
    is checked like the key and the path are."""

    @pytest.fixture(autouse=True)
    def networks(self, served: Served) -> None:
        operator = labelled(None, Name="opnet")
        for ref, document in {
            "opnet": operator,
            OPERATOR_ID: operator,
            OPERATOR_PREFIX: operator,
            SESSION_ID: labelled(Name="n1"),
        }.items():
            served.daemon.routes[("GET", f"/networks/{ref}")] = reply(200, document)

    @pytest.mark.parametrize("route", ["create", "connect"])
    @pytest.mark.parametrize(
        ("network_id", "reason"),
        [
            ("opnet", "network opnet is not a session network"),
            (OPERATOR_ID, f"network {OPERATOR_ID} is not a session network"),
            (OPERATOR_PREFIX, f"network {OPERATOR_PREFIX} is not a session network"),
            ("host", "host network is not allowed"),
            ("container:plain", "network mode container:plain is not allowed"),
        ],
        ids=["name", "full-id", "id-prefix", "host", "container-of-the-operator"],
    )
    def test_a_network_outside_the_session_is_refused_and_never_forwarded(
        self, served: Served, route: str, network_id: str, reason: str
    ) -> None:
        path, body = endpoint_request(route, network_id)

        answer = served.call("POST", path, body)

        assert answer.status == 403
        assert answer.message == f"[DOCKER_REFUSED] POST {path}: {reason}"
        assert served.daemon.forwarded == []

    @pytest.mark.parametrize("route", ["create", "connect"])
    @pytest.mark.parametrize(
        "network_id", ["n1", SESSION_ID, "", None, ABSENT], ids=["name", "id", "empty", "null", "absent"]
    )
    def test_a_session_network_an_empty_value_and_no_key_are_forwarded_unchanged(
        self, served: Served, route: str, network_id: object
    ) -> None:
        path, body = endpoint_request(route, network_id)
        key = "NetworkingConfig" if route == "create" else "EndpointConfig"

        served.call("POST", path, body)

        [seen] = served.daemon.forwarded
        assert json.loads(seen.body)[key] == body[key]


def unavailable(reason: str) -> str:
    """The 503 text for a daemon that is not there, as the Docker client prints it after ``Error response``."""
    return (
        f"[DOCKER_UNAVAILABLE] Docker is not available to agent sessions: {reason}. "
        "See docs/zero-to-ready.md, Docker for agents."
    )


@pytest.mark.unit
class TestAllowedRequestsAreForwarded:
    """An allowed request reaches the daemon on a connection of its own; the daemon's answer comes back as it was."""

    def test_a_ping_is_relayed_as_the_daemon_answered_it(self, served: Served) -> None:
        served.daemon.routes[("GET", "/_ping")] = answer_with(200, b"OK", Api_Version="1.57")

        answer = served.call("GET", "/_ping")

        assert (answer.status, answer.body, answer.headers["api-version"]) == (200, b"OK", "1.57")
        [seen] = served.daemon.forwarded
        assert (seen.method, seen.target) == ("GET", "/_ping")
        assert (seen.headers["host"], seen.headers["connection"]) == ("docker", "close")

    def test_a_head_request_is_relayed_with_no_body(self, served: Served) -> None:
        def head_only(_seen: Seen, conn: socket_module.socket) -> None:
            conn.sendall(response_head(200, 2, "text/plain"))

        served.daemon.routes[("HEAD", "/_ping")] = head_only

        answer = parse_answer(talk(served.socket, build_request("HEAD", "/_ping")))

        assert (answer.status, answer.headers["content-length"], answer.body) == (200, "2", b"")

    def test_the_version_prefix_and_the_query_go_to_the_daemon_as_they_came_and_a_list_is_filtered(
        self, served: Served
    ) -> None:
        answer = served.call("GET", "/v1.24/containers/json?all=1&limit=5")

        assert answer.status == 200
        assert answer.json() == served.world.lookup.summaries
        [seen] = served.daemon.forwarded
        assert seen.path == "/v1.24/containers/json"
        assert (seen.query["all"], seen.query["limit"]) == (["1"], ["5"])
        assert json.loads(seen.query["filters"][0]) == {"label": [f"{LABEL}={SESSION}"]}

    def test_the_error_of_the_daemon_for_an_object_that_does_not_exist_reaches_the_agent_unchanged(
        self, served: Served
    ) -> None:
        answer = served.call("GET", "/containers/ghost/json")

        assert (answer.status, answer.json()) == (404, {"message": "page not found"})
        assert [seen.path for seen in served.daemon.forwarded] == ["/containers/ghost/json"]

    def test_the_error_of_the_daemon_on_an_allowed_call_is_relayed_with_its_status(self, served: Served) -> None:
        served.daemon.routes[("POST", "/containers/c1/stop")] = reply(409, {"message": "conflict"})

        answer = served.call("POST", "/containers/c1/stop")

        assert (answer.status, answer.json()) == (409, {"message": "conflict"})

    def test_a_create_is_forwarded_with_the_session_label_set_and_a_length_that_fits_the_new_body(
        self, served: Served
    ) -> None:
        served.daemon.routes[("POST", "/containers/create")] = reply(201, {"Id": "new", "Warnings": []})
        body = {"Image": "busybox", "Labels": {LABEL: OTHER_SESSION, "keep": "1"}, "HostConfig": {"Memory": 1}}

        answer = served.call("POST", "/v1.41/containers/create?name=web", body)

        assert (answer.status, answer.json()) == (201, {"Id": "new", "Warnings": []})
        [seen] = served.daemon.forwarded
        assert seen.target == "/v1.41/containers/create?name=web"
        assert json.loads(seen.body) == {**body, "Labels": {LABEL: SESSION, "keep": "1"}}
        assert seen.headers["content-length"] == str(len(seen.body))
        assert "transfer-encoding" not in seen.headers

    def test_a_chunked_create_is_read_whole_and_forwarded_with_a_length(self, served: Served) -> None:
        served.daemon.routes[("POST", "/containers/create")] = reply(201, {"Id": "new"})
        document = json.dumps({"Image": "busybox", "Cmd": ["true"]}).encode("utf-8")

        raw = talk(
            served.socket,
            build_request("POST", "/containers/create", chunks=[document[:7], document[7:20], document[20:]]),
        )

        assert parse_answer(raw).status == 201
        [seen] = served.daemon.forwarded
        assert json.loads(seen.body) == {"Image": "busybox", "Cmd": ["true"], "Labels": {LABEL: SESSION}}
        assert seen.headers["content-length"] == str(len(seen.body))
        assert "transfer-encoding" not in seen.headers

    def test_a_body_that_no_rule_reads_is_forwarded_byte_for_byte_whatever_its_size(self, served: Served) -> None:
        served.daemon.routes[("POST", "/build")] = reply(200, {"stream": "done"})
        payload = bytes(range(256)) * ((DOCKER_PROXY_BODY_MAX_BYTES + 5000) // 256)

        answer = served.call("POST", "/build?t=x", payload)

        assert answer.status == 200
        [seen] = served.daemon.forwarded
        assert (seen.target, seen.body) == ("/build?t=x", payload)
        assert seen.headers["content-length"] == str(len(payload))

    def test_a_chunked_body_that_no_rule_reads_is_forwarded_with_its_framing_intact(self, served: Served) -> None:
        served.daemon.routes[("POST", "/build")] = reply(200, {"stream": "done"})
        parts = [b"a" * 70000, b"b" * 10, b"c" * 70000]

        raw = talk(served.socket, build_request("POST", "/build", chunks=parts))

        assert parse_answer(raw).status == 200
        [seen] = served.daemon.forwarded
        assert seen.body == b"".join(parts)
        assert seen.raw_body == b"".join(chunk(part) for part in parts) + b"0\r\n\r\n"
        assert seen.headers["transfer-encoding"] == "chunked"
        assert "content-length" not in seen.headers

    def test_a_chunk_larger_than_a_relay_piece_is_passed_on_before_it_is_whole(
        self, served: Served, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_RELAY_CHUNK_BYTES", 1024)
        progress = threading.Event()
        served.daemon.streams[("POST", "/build")] = counting(progress, threshold=2000)
        size = 10000
        head = build_request("POST", "/build", chunks=[]).split(b"\r\n\r\n")[0] + b"\r\n\r\n"

        with connect(served.socket) as client:
            client.sendall(head + f"{size:x}\r\n".encode("ascii") + b"a" * 3000)
            reached = progress.wait(PATIENCE)
            client.sendall(b"a" * (size - 3000) + b"\r\n0\r\n\r\n")
            answer = parse_answer(read_all(client))

        assert reached
        assert (answer.status, answer.json()) == (200, {"stream": "done"})

    def test_a_stream_that_the_daemon_ends_leaves_no_relay_thread_behind(self, served: Served) -> None:
        received: list[bytes] = []
        end = threading.Event()
        served.daemon.routes[("POST", "/containers/c1/attach")] = hijacking(received, end=end)
        before = set(proxy_threads())

        with connect(served.socket) as client:
            client.sendall(
                build_request("POST", "/containers/c1/attach", headers={"Connection": "Upgrade", "Upgrade": "tcp"})
            )
            read_until(client, b"ready")
            client.sendall(b"x")
            echoed = read_until(client, b"X")
            relays = [thread for thread in proxy_threads() if thread.name.endswith("-relay") and thread not in before]
            end.set()
            rest = read_all(client)
            for thread in relays:
                thread.join(PATIENCE)

        assert (echoed + rest).endswith(b"Xbye")
        assert len(relays) == 1
        assert not relays[0].is_alive()

    def test_the_trailer_of_a_chunked_body_that_no_rule_reads_is_forwarded_too(self, served: Served) -> None:
        served.daemon.routes[("POST", "/build")] = reply(200, {"stream": "done"})
        framing = b"4\r\nabcd\r\n0\r\nX-Digest: 1\r\nX-Other: 2\r\n\r\n"
        head = build_request("POST", "/build", chunks=[]).split(b"\r\n\r\n")[0] + b"\r\n\r\n"

        assert parse_answer(talk(served.socket, head + framing)).status == 200

        [seen] = served.daemon.forwarded
        assert (seen.body, seen.raw_body) == (b"abcd", framing)

    def test_an_answer_that_stops_in_the_middle_ends_with_the_idle_timeout(
        self, served: Served, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_IDLE_TIMEOUT_SECONDS", 0.3)
        gate = threading.Event()
        served.daemon.routes[("GET", "/containers/c1/logs")] = streaming(gate)

        with connect(served.socket) as client:
            client.sendall(build_request("GET", "/containers/c1/logs"))
            received = read_all(client)

        assert received.endswith(chunk(b"one"))
        gate.set()

    def test_what_a_client_sends_while_the_answer_streams_is_read_and_dropped(self, served: Served) -> None:
        gate = threading.Event()
        served.daemon.routes[("GET", "/containers/c1/logs")] = streaming(gate)

        with connect(served.socket) as client:
            client.sendall(build_request("GET", "/containers/c1/logs"))
            read_until(client, chunk(b"one"))
            client.sendall(b"junk the daemon never asked for")
            gate.set()
            rest = read_all(client)

        assert rest.endswith(chunk(b"two") + b"0\r\n\r\n")
        assert [seen.raw_body for seen in served.daemon.forwarded] == [b""]

    def test_hop_by_hop_headers_do_not_reach_the_daemon_and_the_others_do(self, served: Served) -> None:
        headers = {
            "Connection": "keep-alive",
            "Keep-Alive": "timeout=5",
            "Proxy-Connection": "keep-alive",
            "TE": "trailers",
            "Expect": "100-continue",
            "User-Agent": "docker/29.0",
            "X-Registry-Auth": "e30=",
        }

        served.call("GET", "/_ping", headers=headers)

        [seen] = served.daemon.forwarded
        assert seen.headers["connection"] == "close"
        assert {"keep-alive", "proxy-connection", "te", "expect", "upgrade"}.isdisjoint(seen.headers)
        assert (seen.headers["user-agent"], seen.headers["x-registry-auth"]) == ("docker/29.0", "e30=")

    def test_a_request_with_no_host_gets_one_and_a_host_that_was_sent_is_kept(self, served: Served) -> None:
        talk(served.socket, build_request("GET", "/_ping", version="HTTP/1.0"))
        served.call("GET", "/_ping", headers={"Host": "api.local"})

        assert [seen.headers["host"] for seen in served.daemon.forwarded] == ["docker", "api.local"]

    def test_a_large_answer_comes_back_whole(self, served: Served) -> None:
        payload = bytes(range(256)) * 1200
        served.daemon.routes[("GET", "/containers/c1/archive")] = answer_with(200, payload, "application/x-tar")

        answer = served.call("GET", "/containers/c1/archive?path=/")

        assert (answer.status, answer.body) == (200, payload)

    def test_an_answer_that_streams_arrives_as_it_is_produced(self, served: Served) -> None:
        gate = threading.Event()
        served.daemon.routes[("GET", "/containers/c1/logs")] = streaming(gate)

        with connect(served.socket) as client:
            client.sendall(build_request("GET", "/containers/c1/logs?follow=1&stdout=1"))
            first = read_until(client, chunk(b"one"))
            assert b"two" not in first
            gate.set()
            rest = read_all(client)

        assert first.startswith(b"HTTP/1.1 200 OK\r\n")
        assert (first + rest).endswith(chunk(b"two") + b"0\r\n\r\n")

    def test_an_attach_switches_to_a_raw_stream_that_runs_both_ways_and_ends_with_the_half_close(
        self, served: Served
    ) -> None:
        received: list[bytes] = []
        served.daemon.routes[("POST", "/containers/c1/attach")] = hijacking(received)
        upgrade = {"Connection": "Upgrade", "Upgrade": "tcp"}

        with connect(served.socket) as client:
            client.sendall(build_request("POST", "/containers/c1/attach?stream=1&stdout=1", headers=upgrade))
            head = read_until(client, b"ready")
            client.sendall(b"hello")
            read_until(client, b"HELLO")
            names = {thread.name for thread in proxy_threads()}
            client.shutdown(socket_module.SHUT_WR)
            rest = read_all(client)

        assert head.startswith(b"HTTP/1.1 101 UPGRADED\r\n")
        assert (rest, received) == (b"bye", [b"hello"])
        assert {"devbench-docker-proxy", "devbench-docker-proxy-connection", "devbench-docker-proxy-relay"} <= names
        [seen] = served.daemon.forwarded
        assert (seen.headers["connection"], seen.headers["upgrade"]) == ("Upgrade", "tcp")

    def test_an_exec_start_switches_to_a_raw_stream_after_its_body_was_read(self, served: Served) -> None:
        received: list[bytes] = []
        served.daemon.routes[("POST", "/exec/e1/start")] = hijacking(received)
        request = build_request(
            "POST", "/exec/e1/start", b'{"Detach": false, "Tty": false}', {"Connection": "Upgrade", "Upgrade": "tcp"}
        )

        with connect(served.socket) as client:
            client.sendall(request)
            read_until(client, b"ready")
            client.sendall(b"ls")
            read_until(client, b"LS")
            client.shutdown(socket_module.SHUT_WR)
            rest = read_all(client)

        assert (rest, received) == (b"bye", [b"ls"])
        assert served.daemon.forwarded[0].body == b'{"Detach": false, "Tty": false}'

    @pytest.mark.parametrize("path", ["/grpc", "/session"])
    def test_the_buildkit_transport_switches_to_h2c(self, served: Served, path: str) -> None:
        received: list[bytes] = []
        served.daemon.routes[("POST", path)] = hijacking(received, "h2c")

        with connect(served.socket) as client:
            client.sendall(build_request("POST", path, headers={"Connection": "Upgrade", "Upgrade": "h2c"}))
            read_until(client, b"ready")
            client.sendall(b"frame")
            read_until(client, b"FRAME")
            client.shutdown(socket_module.SHUT_WR)
            assert read_all(client) == b"bye"

        [seen] = served.daemon.forwarded
        assert (seen.headers["connection"], seen.headers["upgrade"]) == ("Upgrade", "h2c")
        assert received == [b"frame"]

    def test_a_list_call_is_asked_for_the_label_of_its_own_session_only(self, served: Served) -> None:
        served.call("GET", "/networks")
        served.call("GET", "/volumes?filters=%7B%22dangling%22%3A%5B%22true%22%5D%7D")

        filters = [json.loads(seen.query["filters"][0]) for seen in served.daemon.forwarded]
        assert filters == [
            {"label": [f"{LABEL}={SESSION}"]},
            {"dangling": ["true"], "label": [f"{LABEL}={SESSION}"]},
        ]


@pytest.fixture
def second(world: World, daemon: FakeDaemon) -> Iterator[Served]:
    """A proxy of another session on the same daemon."""
    proxy = serve(world, daemon, OTHER_SESSION, "py")
    yield Served(world, daemon, proxy)
    proxy.stop()


@pytest.mark.unit
class TestOneSessionNeverTouchesAnothers:
    """Two sessions on one daemon: each reaches its own objects and is refused the other's."""

    OPERATIONS: ClassVar[list[tuple[str, str, str, str, str, object]]] = [
        ("GET", "/containers/{}/json", "container", "c1", "other", None),
        ("POST", "/containers/{}/stop", "container", "c1", "other", None),
        ("GET", "/containers/{}/logs", "container", "c1", "other", None),
        ("POST", "/containers/{}/exec", "container", "c1", "other", {"Cmd": ["ls"]}),
        ("DELETE", "/containers/{}", "container", "c1", "other", None),
        ("GET", "/exec/{}/json", "exec instance", "e1", "e2", None),
        ("GET", "/volumes/{}", "volume", "v1", "vx", None),
        ("DELETE", "/volumes/{}", "volume", "v1", "vx", None),
        ("DELETE", "/networks/{}", "network", "n1", "nx", None),
    ]

    @pytest.mark.parametrize(("method", "template", "kind", "mine", "theirs", "body"), OPERATIONS)
    def test_an_object_of_the_session_is_reached_and_one_of_another_is_refused(
        self, served: Served, method: str, template: str, kind: str, mine: str, theirs: str, body: object
    ) -> None:
        reached = served.call(method, template.format(mine), body)
        refused_answer = served.call(method, template.format(theirs), body)

        assert reached.status != 403
        assert [seen.path for seen in served.daemon.forwarded] == [template.format(mine)]
        assert refused_answer.status == 403
        assert refused_answer.message == (
            f"[DOCKER_REFUSED] {method} {template.format(theirs)}: {kind} {theirs} does not belong to this session"
        )

    @pytest.mark.parametrize(("method", "template", "kind", "mine", "theirs", "body"), OPERATIONS)
    def test_the_other_session_sees_it_the_other_way_round(
        self, second: Served, method: str, template: str, kind: str, mine: str, theirs: str, body: object
    ) -> None:
        reached = second.call(method, template.format(theirs), body)
        refused_answer = second.call(method, template.format(mine), body)

        assert reached.status != 403
        assert [seen.path for seen in second.daemon.forwarded] == [template.format(theirs)]
        assert refused_answer.status == 403
        assert refused_answer.message == (
            f"[DOCKER_REFUSED] {method} {template.format(mine)}: {kind} {mine} does not belong to this session"
        )

    def test_each_session_lists_only_its_own_label(self, served: Served, second: Served) -> None:
        served.call("GET", "/containers/json")
        second.call("GET", "/containers/json")

        labels = [json.loads(seen.query["filters"][0])["label"] for seen in served.daemon.forwarded]
        assert labels == [[f"{LABEL}={SESSION}"], [f"{LABEL}={OTHER_SESSION}"]]


@pytest.mark.unit
class TestTheConnection:
    """What the server does with a client that sends too much, too little or the wrong thing, and with a daemon that
    does not answer."""

    def test_a_connection_over_the_cap_gets_a_503_and_the_connections_under_it_are_kept(
        self, served: Served, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_MAX_CONNECTIONS", 2)

        with connect(served.socket) as first, connect(served.socket) as second:
            over = parse_answer(talk(served.socket, build_request("GET", "/_ping")))
            first.sendall(build_request("GET", "/_ping"))
            second.sendall(build_request("GET", "/_ping"))
            kept = [parse_answer(read_all(first)).status, parse_answer(read_all(second)).status]

        assert over.status == 503
        assert over.message == unavailable("too many open connections to the proxy")
        assert "[DOCKER_UNAVAILABLE] too many open connections to the proxy" in served.warnings(caplog)
        assert kept == [404, 404]
        assert len(served.daemon.forwarded) == 2

    @pytest.mark.parametrize(
        ("raw", "half_close"),
        [
            (b"GET /_ping HTTP/2.0\r\nHost: docker\r\n\r\n", False),
            (b"G3T /_ping HTTP/1.1\r\nHost: docker\r\n\r\n", False),
            (b"GET _ping HTTP/1.1\r\nHost: docker\r\n\r\n", False),
            (b"GET /_ping\r\nHost: docker\r\n\r\n", False),
            (b"GET /_ping HTTP/1.1\r\nBad Header\r\n\r\n", False),
            (b"GET /_ping HTTP/1.1\r\nX : y\r\n\r\n", False),
            (b"GET /_ping HTTP/1.1\r\n folded: x\r\n\r\n", False),
            (b"GET /_ping HTTP/1.1\r\nX: a\x01b\r\n\r\n", False),
            (b"GET /_ping HTTP/1.1\nHost: docker\n\n", True),
            (b"GET /_ping HTTP/1.1\r\nHost: dock", True),
        ],
    )
    def test_a_head_that_is_not_one_the_proxy_relays_is_a_400(
        self, served: Served, caplog: pytest.LogCaptureFixture, raw: bytes, half_close: bool
    ) -> None:
        answer = parse_answer(talk(served.socket, raw, half_close=half_close))

        line = "[DOCKER_REFUSED] - -: the request head is not valid"
        assert (answer.status, answer.message) == (400, line)
        assert line in served.warnings(caplog)
        assert served.daemon.seen == []

    @pytest.mark.parametrize(
        ("body", "half_close"),
        [
            (b"zz\r\nabc\r\n0\r\n\r\n", False),
            (b"-5\r\nabc\r\n0\r\n\r\n", False),
            (b"0x3\r\nabc\r\n0\r\n\r\n", False),
            (b"1_0\r\nabcdefghijklmnop\r\n0\r\n\r\n", False),
            (b" 3\r\nabc\r\n0\r\n\r\n", False),
            (b"11111111111111111\r\nabc\r\n0\r\n\r\n", False),
            (b"\r\nabc\r\n0\r\n\r\n", False),
            (b"3\r\nabcXY0\r\n\r\n", False),
            (b"3\r\nab", True),
            (b"3\r\nabc\r\n", True),
            (b"", True),
        ],
    )
    @pytest.mark.parametrize("path", ["/containers/create", "/build"])
    def test_a_chunked_body_that_is_not_well_formed_is_not_forwarded_whole(
        self, served: Served, path: str, body: bytes, half_close: bool
    ) -> None:
        head = build_request("POST", path, chunks=[]).split(b"\r\n\r\n")[0] + b"\r\n\r\n"

        raw = talk(served.socket, head + body, half_close=half_close)

        if path == "/containers/create":
            assert parse_answer(raw).status == 400
            assert (
                parse_answer(raw).message == "[DOCKER_REFUSED] POST /containers/create: the request head is not valid"
            )
        else:
            assert raw == b""
        assert served.daemon.forwarded == []

    def test_a_chunk_that_claims_more_than_the_client_sends_is_never_held_whole(self, served: Served) -> None:
        head = build_request("POST", "/build", chunks=[]).split(b"\r\n\r\n")[0] + b"\r\n\r\n"

        raw = talk(served.socket, head + b"ffffffffffffffff\r\n" + b"x" * 100, half_close=True)

        assert raw == b""
        assert served.daemon.forwarded == []

    def test_a_trailer_with_too_many_lines_is_refused(self, served: Served, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_HEADERS_MAX", 3)
        head = build_request("POST", "/containers/create", chunks=[]).split(b"\r\n\r\n")[0] + b"\r\n\r\n"

        answer = parse_answer(talk(served.socket, head + b"0\r\n" + b"X-T: v\r\n" * 4))

        assert (answer.status, answer.message) == (
            400,
            "[DOCKER_REFUSED] POST /containers/create: the request head is too large",
        )

    def test_a_head_that_never_ends_is_a_400_once_it_is_over_the_limit(
        self, served: Served, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_HEAD_MAX_BYTES", 512)

        answer = parse_answer(talk(served.socket, b"GET /_ping HTTP/1.1\r\nX-Pad: " + b"a" * 1000))

        assert (answer.status, answer.message) == (400, "[DOCKER_REFUSED] - -: the request head is too large")

    def test_a_head_over_the_limit_is_a_400_and_one_at_the_limit_is_relayed(
        self, served: Served, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_HEAD_MAX_BYTES", 512)
        base = b"GET /_ping HTTP/1.1\r\nX-Pad: \r\n\r\n"
        at_limit = base.replace(b"X-Pad: ", b"X-Pad: " + b"a" * (512 - len(base)))

        relayed = parse_answer(talk(served.socket, at_limit))
        too_large = parse_answer(talk(served.socket, at_limit.replace(b"X-Pad: ", b"X-Pad: a")))

        assert len(at_limit) == 512
        assert relayed.status == 404
        assert (too_large.status, too_large.message) == (400, "[DOCKER_REFUSED] - -: the request head is too large")

    def test_a_head_of_a_hundred_headers_is_relayed_and_one_of_a_hundred_and_one_is_a_400(self, served: Served) -> None:
        def head(count: int) -> bytes:
            lines = "".join(f"X-H{number}: v\r\n" for number in range(count))
            return f"GET /_ping HTTP/1.1\r\n{lines}\r\n".encode("ascii")

        assert parse_answer(talk(served.socket, head(100))).status == 404
        too_many = parse_answer(talk(served.socket, head(101)))

        assert (too_many.status, too_many.message) == (400, "[DOCKER_REFUSED] - -: the request head is too large")

    def test_a_client_that_connects_and_says_nothing_costs_nothing_and_is_not_logged(
        self, served: Served, caplog: pytest.LogCaptureFixture
    ) -> None:
        connect(served.socket).close()

        assert served.call("GET", "/_ping").status == 404
        assert served.warnings(caplog) == []

    def test_a_client_that_leaves_in_the_middle_of_a_body_is_dropped_quietly(
        self, served: Served, caplog: pytest.LogCaptureFixture
    ) -> None:
        with connect(served.socket) as client:
            client.sendall(build_request("POST", "/build", b"x" * 100)[:-50])

        assert served.call("GET", "/_ping").status == 404
        assert served.warnings(caplog) == []

    def test_a_daemon_that_is_gone_is_a_503_for_each_request_and_a_daemon_that_is_back_is_used_again(
        self, served: Served, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = served.daemon.path
        served.daemon.close()

        forwarded = served.call("GET", "/_ping")
        inspected = served.call("POST", "/containers/c1/stop")
        revived = FakeDaemon(path)
        revived.routes[("GET", "/_ping")] = answer_with(200, b"OK")
        try:
            back = served.call("GET", "/_ping")
        finally:
            revived.close()

        assert (forwarded.status, forwarded.message) == (503, unavailable("the Docker daemon did not answer"))
        assert (inspected.status, inspected.message) == (503, unavailable("the Docker daemon did not answer"))
        assert served.warnings(caplog).count("[DOCKER_UNAVAILABLE] the Docker daemon did not answer") == 2
        assert (back.status, back.body) == (200, b"OK")

    def test_a_daemon_that_does_not_answer_a_question_of_a_rule_is_a_503(
        self, served: Served, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_UPSTREAM_TIMEOUT_SECONDS", 0.3)
        served.daemon.routes[("GET", "/containers/c1/json")] = served.daemon.hang()

        answer = served.call("POST", "/containers/c1/stop")

        assert (answer.status, answer.message) == (503, unavailable("the Docker daemon did not answer"))
        assert served.daemon.forwarded == []

    def test_a_daemon_that_closes_without_answering_is_a_503(self, served: Served) -> None:
        served.daemon.routes[("POST", "/containers/c1/stop")] = lambda _seen, _conn: None

        answer = served.call("POST", "/containers/c1/stop")

        assert (answer.status, answer.message) == (503, unavailable("the Docker daemon did not answer"))

    def test_an_answer_that_never_comes_ends_with_the_idle_timeout_and_the_client_sees_the_end(
        self, served: Served, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_IDLE_TIMEOUT_SECONDS", 0.3)
        served.daemon.routes[("POST", "/build")] = served.daemon.hang()

        assert talk(served.socket, build_request("POST", "/build", b"ctx")) == b""

    def test_a_failure_inside_the_proxy_is_a_503_and_the_proxy_goes_on(
        self, served: Served, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken(_request: Request, _context: RuleContext) -> Decision:
            raise ValueError("a bug in a rule")

        monkeypatch.setattr(docker_proxy, "evaluate", broken)

        answer = served.call("GET", "/_ping")
        monkeypatch.undo()

        assert (answer.status, answer.message) == (503, unavailable("the proxy failed on this request"))
        assert served.call("GET", "/_ping").status == 404


@pytest.mark.unit
class TestTheLifeOfTheProxy:
    """Start, stop, the mode with no daemon, and the removal of what the session made."""

    def test_the_socket_is_owner_only_and_a_client_can_connect_as_soon_as_start_returns(self, served: Served) -> None:
        assert stat.S_IMODE(served.socket.stat().st_mode) == 0o600

        connect(served.socket).close()

    def test_a_stopped_proxy_has_no_thread_no_socket_and_stops_again_without_error(self, served: Served) -> None:
        served.call("GET", "/_ping")
        served.call("POST", "/auth", {})

        served.proxy.stop()
        served.proxy.stop()

        assert proxy_threads() == []
        assert not served.socket.exists()
        with pytest.raises(OSError):
            connect(served.socket)

    def test_a_proxy_cannot_be_started_twice_nor_over_another_that_serves(
        self, served: Served, world: World, daemon: FakeDaemon
    ) -> None:
        with pytest.raises(RuntimeError, match="the Docker proxy is already started"):
            served.proxy.start()
        twin = DockerProxy(served.socket, session=SESSION, mounts=world.policy, upstream=daemon.path)

        with pytest.raises(RuntimeError, match=f"another Docker proxy is already serving {served.socket}"):
            twin.start()

        assert served.call("GET", "/_ping").status == 404

    def test_a_socket_path_the_platform_cannot_bind_is_an_error_that_names_the_setting(
        self, world: World, daemon: FakeDaemon
    ) -> None:
        proxy = DockerProxy(
            isolated_state_home() / ("d" * 120) / "docker.sock",
            session=SESSION,
            mounts=world.policy,
            upstream=daemon.path,
        )

        with pytest.raises(RuntimeError, match=r"cannot bind the Docker proxy socket .*XDG_STATE_HOME"):
            proxy.start()

        proxy.stop()
        assert proxy_threads() == []

    def test_a_proxy_that_is_stopped_makes_no_new_connection_to_the_daemon_and_still_closes_what_it_is_given(
        self, served: Served
    ) -> None:
        served.proxy.stop()
        sock = socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM)

        with pytest.raises(UpstreamError):
            served.proxy.connect_upstream()
        served.proxy.release(sock)

        assert sock.fileno() == -1

    def test_a_proxy_with_no_daemon_makes_no_connection_to_it(self, world: World) -> None:
        proxy = DockerProxy(
            isolated_state_home() / "nd" / "docker.sock", session=SESSION, mounts=world.policy, upstream=None
        )

        with proxy, pytest.raises(UpstreamError):
            proxy.connect_upstream()

    def test_the_context_manager_starts_and_stops_even_when_its_body_fails(
        self, world: World, daemon: FakeDaemon
    ) -> None:
        proxy = DockerProxy(
            isolated_state_home() / "cm" / "docker.sock", session=SESSION, mounts=world.policy, upstream=daemon.path
        )

        with pytest.raises(RuntimeError, match="the body failed"):
            with proxy:
                connect(proxy.socket).close()
                raise RuntimeError("the body failed")

        assert not proxy.socket.exists()
        assert proxy_threads() == []

    def test_a_proxy_stopped_while_a_stream_is_open_closes_it_and_leaves_no_thread(self, served: Served) -> None:
        received: list[bytes] = []
        served.daemon.routes[("POST", "/containers/c1/attach")] = hijacking(received)

        with connect(served.socket) as client:
            client.sendall(
                build_request("POST", "/containers/c1/attach", headers={"Connection": "Upgrade", "Upgrade": "tcp"})
            )
            read_until(client, b"ready")
            client.sendall(b"ping")
            read_until(client, b"PING")

            served.proxy.stop()

            assert read_all(client) == b""
        assert proxy_threads() == []

    def test_a_proxy_stopped_while_the_daemon_is_silent_returns_and_leaves_no_thread(
        self, served: Served, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_UPSTREAM_TIMEOUT_SECONDS", 0.3)
        served.daemon.routes[("POST", "/build")] = served.daemon.hang()

        with connect(served.socket) as client:
            client.sendall(build_request("POST", "/build", b"ctx"))
            assert served.daemon.arrived.wait(PATIENCE)

            served.proxy.stop()

            assert read_all(client) == b""
        assert proxy_threads() == []

    def test_stop_returns_only_when_the_serving_thread_has_ended(
        self, world: World, daemon: FakeDaemon, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        serve = docker_proxy._Server.serve_forever
        linger = threading.Event()

        def lingering(server: docker_proxy._Server, *args: Any, **kwargs: Any) -> None:
            serve(server, *args, **kwargs)
            linger.wait(LINGER)

        monkeypatch.setattr(docker_proxy._Server, "serve_forever", lingering)
        proxy = DockerProxy(
            isolated_state_home() / "sf" / "docker.sock", session=SESSION, mounts=world.policy, upstream=daemon.path
        )
        proxy.start()

        proxy.stop()

        assert proxy_threads() == []

    def test_stop_returns_only_when_the_thread_of_every_connection_has_ended(
        self, served: Served, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        serve = docker_proxy._Server._serve
        linger = threading.Event()

        def lingering(server: docker_proxy._Server, request: Any, client_address: Any) -> None:
            serve(server, request, client_address)
            linger.wait(LINGER)

        monkeypatch.setattr(docker_proxy._Server, "_serve", lingering)
        served.daemon.routes[("POST", "/containers/c1/attach")] = hijacking([])

        with connect(served.socket) as client:
            client.sendall(
                build_request("POST", "/containers/c1/attach", headers={"Connection": "Upgrade", "Upgrade": "tcp"})
            )
            read_until(client, b"ready")

            served.proxy.stop()

            assert proxy_threads() == []
            assert read_all(client) == b""

    def test_with_no_daemon_every_request_is_a_503_and_the_cause_is_logged_once_at_start(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.INFO, logger=docker_proxy.__name__)
        proxy = DockerProxy(
            isolated_state_home() / "nd" / "docker.sock",
            session=SESSION,
            mounts=world.policy,
            upstream=None,
            no_daemon_reason="no Docker daemon socket was found",
        )
        text = unavailable("no Docker daemon socket was found")
        with proxy:
            answers = [
                call(proxy.socket, "GET", "/_ping"),
                call(proxy.socket, "GET", "/v1.41/version"),
                call(proxy.socket, "POST", "/containers/create", {"Image": "x", "HostConfig": {"Privileged": True}}),
                call(proxy.socket, "POST", "/images/busybox/push", {}),
                call(proxy.socket, "GET", "/containers/c1/json"),
            ]

        assert [(answer.status, answer.message) for answer in answers] == [(503, text)] * 5
        assert proxy.unavailable == text
        assert warnings_of(caplog) == ["[DOCKER_UNAVAILABLE] no Docker daemon socket was found"]
        assert not [record for record in caplog.records if "DOCKER_SESSION_CLEANED" in record.getMessage()]

    def test_a_proxy_that_is_disabled_answers_every_later_request_with_its_message_and_removes_nothing(
        self, served: Served, caplog: pytest.LogCaptureFixture
    ) -> None:
        message = "[DOCKER_PROBE_FAILED] image: the probe image could not be pulled"
        assert served.proxy.unavailable is None

        served.proxy.disable(message)
        answers = [served.call("GET", "/_ping"), served.call("GET", "/containers/json")]
        served.proxy.stop()

        assert [(answer.status, answer.message) for answer in answers] == [(503, message)] * 2
        assert served.proxy.unavailable == message
        assert served.daemon.seen == []


def hold_session_objects(daemon: FakeDaemon) -> None:
    """Make the stand-in daemon list two containers, a network and two volumes, and delete each of them."""
    daemon.routes[("GET", "/containers/json")] = reply(200, [{"Id": "c1"}, {"Id": "c2"}])
    daemon.routes[("GET", "/networks")] = reply(200, [{"Id": "n1"}])
    daemon.routes[("GET", "/volumes")] = reply(200, {"Volumes": [{"Name": "v1"}, {"Name": "v2"}]})
    for path in ("/containers/c1", "/containers/c2", "/networks/n1", "/volumes/v1", "/volumes/v2"):
        daemon.routes[("DELETE", path)] = reply(204)


@pytest.mark.unit
class TestTheCleanup:
    """When the proxy stops it removes the containers, networks and volumes of the session through the daemon."""

    def test_the_containers_go_first_then_the_networks_then_the_volumes_each_asked_for_by_the_session_label(
        self, served: Served, caplog: pytest.LogCaptureFixture
    ) -> None:
        hold_session_objects(served.daemon)

        served.proxy.stop()

        assert [(seen.method, seen.path) for seen in served.daemon.seen] == [
            ("GET", "/containers/json"),
            ("GET", "/networks"),
            ("GET", "/volumes"),
            ("DELETE", "/containers/c1"),
            ("DELETE", "/containers/c2"),
            ("DELETE", "/networks/n1"),
            ("DELETE", "/volumes/v1"),
            ("DELETE", "/volumes/v2"),
        ]
        for seen in served.daemon.seen[:3]:
            assert json.loads(seen.query["filters"][0]) == {"label": [f"{LABEL}={SESSION}"]}
        assert served.daemon.seen[0].query["all"] == ["1"]
        assert [seen.query for seen in served.daemon.seen[3:5]] == [{"force": ["1"], "v": ["1"]}] * 2
        assert [seen.query for seen in served.daemon.seen[5:]] == [{}] * 3
        assert any(
            record.levelno == logging.INFO
            and record.getMessage() == "[DOCKER_SESSION_CLEANED] containers=2 networks=1 volumes=2"
            for record in caplog.records
        )

    def test_a_session_that_made_nothing_removes_nothing_and_says_so(
        self, served: Served, caplog: pytest.LogCaptureFixture
    ) -> None:
        served.daemon.routes[("GET", "/containers/json")] = reply(200, [])

        served.proxy.stop()

        assert [seen.method for seen in served.daemon.seen] == ["GET", "GET", "GET"]
        assert "[DOCKER_SESSION_CLEANED] containers=0 networks=0 volumes=0" in [r.getMessage() for r in caplog.records]

    def test_the_socket_is_gone_before_the_first_object_is_removed(self, served: Served) -> None:
        seen_at_listing: list[bool] = []

        def listing(seen: Seen, conn: socket_module.socket) -> None:
            seen_at_listing.append(served.socket.exists())
            reply(200, [])(seen, conn)

        served.daemon.routes[("GET", "/containers/json")] = listing

        served.proxy.stop()

        assert seen_at_listing == [False]

    def test_an_object_that_is_already_gone_is_not_a_failure(
        self, served: Served, caplog: pytest.LogCaptureFixture
    ) -> None:
        hold_session_objects(served.daemon)
        served.daemon.routes[("DELETE", "/containers/c1")] = reply(404, {"message": "no such container"})

        served.proxy.stop()

        assert "[DOCKER_SESSION_CLEANED] containers=2 networks=1 volumes=2" in [r.getMessage() for r in caplog.records]
        assert [seen.method for seen in served.daemon.seen].count("DELETE") == 5

    def test_a_removal_that_fails_is_logged_nothing_after_it_is_tried_and_stop_returns(
        self, served: Served, caplog: pytest.LogCaptureFixture
    ) -> None:
        hold_session_objects(served.daemon)
        served.daemon.routes[("DELETE", "/containers/c2")] = reply(500, {"message": "boom"})

        served.proxy.stop()

        assert "[DOCKER_CLEANUP_FAILED] the Docker daemon did not answer" in served.warnings(caplog)
        assert [(seen.method, seen.path) for seen in served.daemon.seen if seen.method == "DELETE"] == [
            ("DELETE", "/containers/c1"),
            ("DELETE", "/containers/c2"),
        ]
        assert proxy_threads() == []

    def test_a_failure_of_any_kind_in_the_removal_is_logged_and_stop_returns_and_a_second_stop_does_nothing(
        self, served: Served, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken(_client: DaemonClient, *, timeout: float) -> tuple[int, int, int]:
            raise RuntimeError("boom")

        monkeypatch.setattr(DaemonClient, "remove_session_objects", broken)

        served.proxy.stop()
        served.proxy.stop()

        assert not served.socket.exists()
        assert served.warnings(caplog) == ["[DOCKER_CLEANUP_FAILED] boom"]
        assert proxy_threads() == []

    def test_a_daemon_that_is_gone_makes_the_cleanup_fail_in_the_log_and_not_in_stop(
        self, served: Served, caplog: pytest.LogCaptureFixture
    ) -> None:
        served.daemon.close()

        served.proxy.stop()

        assert "[DOCKER_CLEANUP_FAILED] the Docker daemon did not answer" in served.warnings(caplog)

    def test_a_daemon_that_hangs_is_waited_for_only_as_long_as_the_bound(
        self, served: Served, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_CLEANUP_TIMEOUT_SECONDS", 0.3)
        served.daemon.routes[("GET", "/containers/json")] = served.daemon.hang()

        served.proxy.stop()

        assert any(line.startswith("[DOCKER_CLEANUP_FAILED] ") for line in served.warnings(caplog))
        served.daemon.release.set()
        for thread in proxy_threads():
            thread.join(PATIENCE)
        assert proxy_threads() == []

    def test_a_cleanup_that_outlasts_its_bound_is_given_up_with_a_line_of_its_own(
        self, served: Served, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gate = threading.Event()

        def stuck(_client: DaemonClient, *, timeout: float) -> tuple[int, int, int]:
            gate.wait(PATIENCE)
            return (0, 0, 0)

        monkeypatch.setattr(DaemonClient, "remove_session_objects", stuck)
        monkeypatch.setattr(constants_module, "DOCKER_PROXY_CLEANUP_TIMEOUT_SECONDS", 0.3)

        served.proxy.stop()

        assert served.warnings(caplog) == [
            "[DOCKER_CLEANUP_FAILED] the removal of the session's objects did not finish within 0.3 seconds"
        ]
        gate.set()
        for thread in proxy_threads():
            thread.join(PATIENCE)

    def test_the_objects_of_the_session_are_removed_by_the_client_too(self, daemon: FakeDaemon) -> None:
        hold_session_objects(daemon)

        assert DaemonClient(daemon.path, SESSION).remove_session_objects(timeout=PATIENCE) == (2, 1, 2)

    def test_a_refusal_by_the_daemon_other_than_a_missing_object_stops_the_removal(self, daemon: FakeDaemon) -> None:
        hold_session_objects(daemon)
        daemon.routes[("DELETE", "/networks/n1")] = reply(409, {"message": "network has active endpoints"})

        with pytest.raises(UpstreamError):
            DaemonClient(daemon.path, SESSION).remove_session_objects(timeout=PATIENCE)

        assert [seen.path for seen in daemon.seen if seen.method == "DELETE"] == [
            "/containers/c1",
            "/containers/c2",
            "/networks/n1",
        ]


@pytest.mark.unit
class TestTheDaemonClient:
    """The proxy's own client of the daemon: bounded, one connection per call, every failure an UpstreamError."""

    def test_a_call_returns_the_status_and_the_decoded_body(self, daemon: FakeDaemon) -> None:
        daemon.routes[("GET", "/info")] = reply(200, {"Name": "d"})
        daemon.routes[("POST", "/x")] = reply(204)

        client = DaemonClient(daemon.path, SESSION)

        assert client.call("GET", "/info") == (200, {"Name": "d"})
        assert client.call("POST", "/x") == (204, None)

    @pytest.mark.parametrize(
        "handler",
        [answer_with(200, b"not json"), answer_with(200, b"\xff\xfe"), lambda _seen, _conn: None],
        ids=["text", "bytes", "closed"],
    )
    def test_an_answer_that_is_not_json_or_not_there_is_an_upstream_error(
        self, daemon: FakeDaemon, handler: Handler
    ) -> None:
        daemon.routes[("GET", "/info")] = handler

        with pytest.raises(UpstreamError, match="the Docker daemon did not answer"):
            DaemonClient(daemon.path, SESSION).call("GET", "/info")

    def test_a_daemon_that_does_not_exist_and_a_call_that_times_out_are_upstream_errors(
        self, daemon: FakeDaemon
    ) -> None:
        daemon.routes[("GET", "/info")] = daemon.hang()

        with pytest.raises(UpstreamError):
            DaemonClient(daemon.path.with_name("absent.sock"), SESSION).call("GET", "/info")
        with pytest.raises(UpstreamError):
            DaemonClient(daemon.path, SESSION).call("GET", "/info", timeout=0.2)

    def test_with_no_socket_every_call_is_an_upstream_error(self) -> None:
        client = DaemonClient(None, SESSION)

        for call in (
            lambda: client.call("GET", "/info"),
            lambda: client.inspect("container", "c1"),
            client.session_containers,
            lambda: client.listing("/volumes"),
            lambda: client.remove_session_objects(timeout=1),
        ):
            with pytest.raises(UpstreamError):
                call()

    def test_an_inspect_gives_the_document_none_for_a_missing_object_and_an_error_for_anything_else(
        self, daemon: FakeDaemon
    ) -> None:
        daemon.routes[("GET", "/containers/c1/json")] = reply(200, {"Id": "c1"})
        daemon.routes[("GET", "/containers/sick/json")] = reply(500, {"message": "boom"})
        daemon.routes[("GET", "/containers/odd/json")] = reply(200, ["not", "an", "object"])
        client = DaemonClient(daemon.path, SESSION)

        assert client.inspect("container", "c1") == {"Id": "c1"}
        assert client.inspect("container", "ghost") is None
        for ref in ("sick", "odd"):
            with pytest.raises(UpstreamError):
                client.inspect("container", ref)

    @pytest.mark.parametrize(
        ("kind", "ref", "path"),
        [
            ("container", "a b", "/containers/a%20b/json"),
            ("exec", "e/1", "/exec/e%2F1/json"),
            ("volume", "v?x=1", "/volumes/v%3Fx%3D1"),
            ("network", "n#1", "/networks/n%231"),
        ],
    )
    def test_a_reference_is_quoted_into_the_path_it_asks_for(
        self, daemon: FakeDaemon, kind: str, ref: str, path: str
    ) -> None:
        DaemonClient(daemon.path, SESSION).inspect(kind, ref)

        assert [seen.path for seen in daemon.seen] == [path]

    def test_the_session_containers_are_listed_with_all_and_the_label_filter(self, daemon: FakeDaemon) -> None:
        daemon.routes[("GET", "/containers/json")] = reply(200, [{"Id": "c1", "Mounts": []}])

        listed = DaemonClient(daemon.path, SESSION).session_containers()

        assert listed == [{"Id": "c1", "Mounts": []}]
        [seen] = daemon.seen
        assert seen.query["all"] == ["1"]
        assert json.loads(seen.query["filters"][0]) == {"label": [f"{LABEL}={SESSION}"]}

    @pytest.mark.parametrize(
        "handler", [reply(500, {"message": "boom"}), reply(200, {"not": "a list"})], ids=["500", "object"]
    )
    def test_a_listing_that_fails_or_is_not_a_list_is_an_upstream_error(
        self, daemon: FakeDaemon, handler: Handler
    ) -> None:
        daemon.routes[("GET", "/containers/json")] = handler

        with pytest.raises(UpstreamError):
            DaemonClient(daemon.path, SESSION).session_containers()


# ---------------------------------------------------------------------------------------------------------------------
# A recorded session
# ---------------------------------------------------------------------------------------------------------------------

IMAGE_NAME = "registry.invalid/library/busybox"
API_PREFIX = "/v1.57"
LIST_PATHS = ("/containers/json", "/networks", "/volumes")

#: The requests that a Docker 29 client and Compose 5.8 sent through this proxy to a real daemon (API 1.57) for
#: ``docker pull`` of an image by digest, ``docker compose up -d`` and ``down -v`` of a project of two services (a
#: named volume, the project network, a memory limit, no ports) and ``docker run -v /data`` with ``docker rm -v``, each
#: with the status the daemon gave. The session label was added by the proxy, so it is not in them. Ids, hashes, names
#: and paths are replaced by ``<name>`` and ``<id:n>`` (a 64-digit hex number built from n) and filled in at run time;
#: ``keep`` names the id that a create returns, which the steps after it use.
RECORDED_SESSION = json.loads(
    r"""[
{"method": "HEAD", "path": "/_ping", "query": [], "status": 200},
{
 "method": "POST",
 "path": "/images/create",
 "query": [["fromImage", "<image_name>"], ["tag", "sha256:<digest>"]],
 "status": 200
},
{"method": "HEAD", "path": "/_ping", "query": [], "status": 200},
{"method": "HEAD", "path": "/_ping", "query": [], "status": 200},
{
 "method": "GET",
 "path": "/images/<image_name>@sha256:<digest>/json",
 "query": [["manifests", "1"]],
 "status": 200
},
{
 "method": "GET",
 "path": "/containers/json",
 "query": [
  ["all", "1"],
  ["filters", {"label": ["com.docker.compose.config-hash", "com.docker.compose.project=<project>"]}]
 ],
 "status": 200
},
{
 "method": "GET",
 "path": "/networks",
 "query": [["filters", {"label": ["com.docker.compose.project=<project>"]}]],
 "status": 200
},
{
 "method": "GET",
 "path": "/volumes",
 "query": [["filters", {"label": ["com.docker.compose.project=<project>"]}]],
 "status": 200
},
{"method": "GET", "path": "/networks/<project>_default", "query": [], "status": 404},
{"method": "GET", "path": "/volumes/<project>_dbdata", "query": [], "status": 404},
{
 "body": {
  "Labels": {
   "com.docker.compose.config-hash": "<id:2>", "com.docker.compose.project": "<project>",
   "com.docker.compose.version": "5.8.1", "com.docker.compose.volume": "dbdata"
  },
  "Name": "<project>_dbdata"
 },
 "method": "POST",
 "path": "/volumes/create",
 "query": [],
 "status": 201
},
{
 "body": {
  "Attachable": false,
  "ConfigFrom": null,
  "ConfigOnly": false,
  "Driver": "",
  "IPAM": null,
  "Ingress": false,
  "Internal": false,
  "Labels": {
   "com.docker.compose.config-hash": "<id:3>", "com.docker.compose.network": "default",
   "com.docker.compose.project": "<project>", "com.docker.compose.version": "5.8.1"
  },
  "Name": "<project>_default",
  "Options": null,
  "Scope": ""
 },
 "keep": "net_id",
 "method": "POST",
 "path": "/networks/create",
 "query": [],
 "status": 201
},
{
 "body": {
  "AttachStderr": true,
  "AttachStdin": false,
  "AttachStdout": true,
  "Cmd": ["sh", "-c", "echo db-content > /data/db.txt && exec httpd -f -p 8080 -h /data"],
  "Domainname": "",
  "Entrypoint": null,
  "Env": null,
  "HostConfig": {
   "AutoRemove": false, "Binds": ["<project>_dbdata:/data:rw"], "BlkioDeviceReadBps": null,
   "BlkioDeviceReadIOps": null, "BlkioDeviceWriteBps": null, "BlkioDeviceWriteIOps": null, "BlkioWeight": 0,
   "BlkioWeightDevice": null, "CapAdd": null, "CapDrop": null, "Cgroup": "", "CgroupParent": "",
   "CgroupnsMode": "", "ConsoleSize": [0, 0], "ContainerIDFile": "", "CpuCount": 0, "CpuPercent": 0,
   "CpuPeriod": 0, "CpuQuota": 0, "CpuRealtimePeriod": 0, "CpuRealtimeRuntime": 0, "CpuShares": 0,
   "CpusetCpus": "", "CpusetMems": "", "DeviceCgroupRules": null, "DeviceRequests": null, "Devices": null,
   "Dns": null, "DnsOptions": null, "DnsSearch": null, "ExtraHosts": [], "GroupAdd": null,
   "IOMaximumBandwidth": 0, "IOMaximumIOps": 0, "IpcMode": "", "Isolation": "", "Links": null,
   "LogConfig": {"Config": null, "Type": ""}, "MaskedPaths": null, "Memory": 67108864,
   "MemoryReservation": 0, "MemorySwap": 0, "MemorySwappiness": null, "NanoCpus": 0,
   "NetworkMode": "<project>_default", "OomKillDisable": false, "OomScoreAdj": 0, "PidMode": "",
   "PidsLimit": null, "PortBindings": {}, "Privileged": false, "PublishAllPorts": false,
   "ReadonlyPaths": null, "ReadonlyRootfs": false, "RestartPolicy": {"MaximumRetryCount": 0, "Name": "no"},
   "SecurityOpt": null, "ShmSize": 0, "UTSMode": "", "Ulimits": null, "UsernsMode": "", "VolumeDriver": "",
   "VolumesFrom": null
  },
  "Hostname": "",
  "Image": "<image_name>@sha256:<digest>",
  "Labels": {
   "com.docker.compose.config-hash": "<id:4>", "com.docker.compose.container-number": "1",
   "com.docker.compose.depends_on": "", "com.docker.compose.image": "sha256:<id:5>",
   "com.docker.compose.oneoff": "False", "com.docker.compose.project": "<project>",
   "com.docker.compose.project.config_files": "/work/compose.yaml",
   "com.docker.compose.project.working_dir": "/work", "com.docker.compose.service": "db",
   "com.docker.compose.version": "5.8.1"
  },
  "NetworkingConfig": {
   "EndpointsConfig": {
    "<project>_default": {
     "Aliases": ["<project>-db-1", "db"], "DNSNames": null, "DriverOpts": null, "EndpointID": "",
     "Gateway": "", "GlobalIPv6Address": "", "GlobalIPv6PrefixLen": 0, "GwPriority": 0, "IPAMConfig": null,
     "IPAddress": "", "IPPrefixLen": 0, "IPv6Gateway": "", "Links": null, "MacAddress": "", "NetworkID": ""
    }
   }
  },
  "OpenStdin": false,
  "StdinOnce": false,
  "StopTimeout": 1,
  "Tty": false,
  "User": "",
  "Volumes": null,
  "WorkingDir": ""
 },
 "keep": "db",
 "method": "POST",
 "path": "/containers/create",
 "query": [["name", "<project>-db-1"]],
 "status": 201
},
{"method": "GET", "path": "/containers/<db>/json", "query": [], "status": 200},
{
 "body": {
  "AttachStderr": true,
  "AttachStdin": false,
  "AttachStdout": true,
  "Cmd": ["sh", "-c", "sleep 2; wget -qO- http://db:8080/db.txt; sleep 1"],
  "Domainname": "",
  "Entrypoint": null,
  "Env": null,
  "HostConfig": {
   "AutoRemove": false, "Binds": null, "BlkioDeviceReadBps": null, "BlkioDeviceReadIOps": null,
   "BlkioDeviceWriteBps": null, "BlkioDeviceWriteIOps": null, "BlkioWeight": 0, "BlkioWeightDevice": null,
   "CapAdd": null, "CapDrop": null, "Cgroup": "", "CgroupParent": "", "CgroupnsMode": "",
   "ConsoleSize": [0, 0], "ContainerIDFile": "", "CpuCount": 0, "CpuPercent": 0, "CpuPeriod": 0,
   "CpuQuota": 0, "CpuRealtimePeriod": 0, "CpuRealtimeRuntime": 0, "CpuShares": 0, "CpusetCpus": "",
   "CpusetMems": "", "DeviceCgroupRules": null, "DeviceRequests": null, "Devices": null, "Dns": null,
   "DnsOptions": null, "DnsSearch": null, "ExtraHosts": [], "GroupAdd": null, "IOMaximumBandwidth": 0,
   "IOMaximumIOps": 0, "IpcMode": "", "Isolation": "", "Links": null,
   "LogConfig": {"Config": null, "Type": ""}, "MaskedPaths": null, "Memory": 67108864,
   "MemoryReservation": 0, "MemorySwap": 0, "MemorySwappiness": null, "NanoCpus": 0,
   "NetworkMode": "<project>_default", "OomKillDisable": false, "OomScoreAdj": 0, "PidMode": "",
   "PidsLimit": null, "PortBindings": {}, "Privileged": false, "PublishAllPorts": false,
   "ReadonlyPaths": null, "ReadonlyRootfs": false, "RestartPolicy": {"MaximumRetryCount": 0, "Name": "no"},
   "SecurityOpt": null, "ShmSize": 0, "UTSMode": "", "Ulimits": null, "UsernsMode": "", "VolumeDriver": "",
   "VolumesFrom": null
  },
  "Hostname": "",
  "Image": "<image_name>@sha256:<digest>",
  "Labels": {
   "com.docker.compose.config-hash": "<id:6>", "com.docker.compose.container-number": "1",
   "com.docker.compose.depends_on": "db:service_started:false", "com.docker.compose.image": "sha256:<id:5>",
   "com.docker.compose.oneoff": "False", "com.docker.compose.project": "<project>",
   "com.docker.compose.project.config_files": "/work/compose.yaml",
   "com.docker.compose.project.working_dir": "/work", "com.docker.compose.service": "app",
   "com.docker.compose.version": "5.8.1"
  },
  "NetworkingConfig": {
   "EndpointsConfig": {
    "<project>_default": {
     "Aliases": ["<project>-app-1", "app"], "DNSNames": null, "DriverOpts": null, "EndpointID": "",
     "Gateway": "", "GlobalIPv6Address": "", "GlobalIPv6PrefixLen": 0, "GwPriority": 0, "IPAMConfig": null,
     "IPAddress": "", "IPPrefixLen": 0, "IPv6Gateway": "", "Links": null, "MacAddress": "", "NetworkID": ""
    }
   }
  },
  "OpenStdin": false,
  "StdinOnce": false,
  "StopTimeout": 1,
  "Tty": false,
  "User": "",
  "Volumes": null,
  "WorkingDir": ""
 },
 "keep": "app",
 "method": "POST",
 "path": "/containers/create",
 "query": [["name", "<project>-app-1"]],
 "status": 201
},
{"method": "GET", "path": "/containers/<app>/json", "query": [], "status": 200},
{"method": "POST", "path": "/containers/<db>/start", "query": [], "status": 204},
{"method": "POST", "path": "/containers/<app>/start", "query": [], "status": 204},
{"method": "HEAD", "path": "/_ping", "query": [], "status": 200},
{
 "method": "GET",
 "path": "/containers/json",
 "query": [
  ["all", "1"],
  [
   "filters",
   {
    "label": [
     "com.docker.compose.config-hash",
     "com.docker.compose.oneoff=False",
     "com.docker.compose.project=<project>"
    ]
   }
  ]
 ],
 "status": 200
},
{"method": "POST", "path": "/containers/<app>/stop", "query": [], "status": 204},
{"method": "DELETE", "path": "/containers/<app>", "query": [["force", "1"], ["v", "1"]], "status": 204},
{"method": "POST", "path": "/containers/<db>/stop", "query": [], "status": 204},
{"method": "DELETE", "path": "/containers/<db>", "query": [["force", "1"], ["v", "1"]], "status": 204},
{
 "method": "GET",
 "path": "/containers/json",
 "query": [
  ["all", "1"],
  ["filters", {"label": ["com.docker.compose.hook=pre_start", "com.docker.compose.project=<project>"]}]
 ],
 "status": 200
},
{
 "method": "GET",
 "path": "/networks",
 "query": [
  ["filters", {"label": ["com.docker.compose.project=<project>", "com.docker.compose.relay-network"]}]
 ],
 "status": 200
},
{
 "method": "GET",
 "path": "/networks",
 "query": [
  ["filters", {"label": ["com.docker.compose.network=default", "com.docker.compose.project=<project>"]}]
 ],
 "status": 200
},
{"method": "GET", "path": "/volumes/<project>_dbdata", "query": [], "status": 200},
{"method": "GET", "path": "/networks/<net_id>", "query": [], "status": 200},
{"method": "DELETE", "path": "/volumes/<project>_dbdata", "query": [["force", "1"]], "status": 204},
{"method": "DELETE", "path": "/networks/<net_id>", "query": [], "status": 204},
{"method": "HEAD", "path": "/_ping", "query": [], "status": 200},
{"method": "HEAD", "path": "/_ping", "query": [], "status": 200},
{
 "body": {
  "AttachStderr": true,
  "AttachStdin": false,
  "AttachStdout": true,
  "Cmd": ["true"],
  "Domainname": "",
  "Entrypoint": null,
  "Env": null,
  "HostConfig": {
   "AutoRemove": false, "Binds": null, "BlkioDeviceReadBps": [], "BlkioDeviceReadIOps": [],
   "BlkioDeviceWriteBps": [], "BlkioDeviceWriteIOps": [], "BlkioWeight": 0, "BlkioWeightDevice": [],
   "CapAdd": null, "CapDrop": null, "Cgroup": "", "CgroupParent": "", "CgroupnsMode": "",
   "ConsoleSize": [0, 0], "ContainerIDFile": "", "CpuCount": 0, "CpuPercent": 0, "CpuPeriod": 0,
   "CpuQuota": 0, "CpuRealtimePeriod": 0, "CpuRealtimeRuntime": 0, "CpuShares": 0, "CpusetCpus": "",
   "CpusetMems": "", "DeviceCgroupRules": null, "DeviceRequests": null, "Devices": [], "Dns": null,
   "DnsOptions": [], "DnsSearch": [], "ExtraHosts": null, "GroupAdd": null, "IOMaximumBandwidth": 0,
   "IOMaximumIOps": 0, "IpcMode": "", "Isolation": "", "Links": null,
   "LogConfig": {"Config": {}, "Type": ""}, "MaskedPaths": null, "Memory": 67108864, "MemoryReservation": 0,
   "MemorySwap": 0, "MemorySwappiness": -1, "NanoCpus": 0, "NetworkMode": "default", "OomKillDisable": false,
   "OomScoreAdj": 0, "PidMode": "", "PidsLimit": 0, "PortBindings": {}, "Privileged": false,
   "PublishAllPorts": false, "ReadonlyPaths": null, "ReadonlyRootfs": false,
   "RestartPolicy": {"MaximumRetryCount": 0, "Name": "no"}, "SecurityOpt": null, "ShmSize": 0, "UTSMode": "",
   "Ulimits": null, "UsernsMode": "", "VolumeDriver": "", "VolumesFrom": null
  },
  "Hostname": "",
  "Image": "<image_name>@sha256:<digest>",
  "Labels": {},
  "NetworkingConfig": {
   "EndpointsConfig": {
    "default": {
     "Aliases": null, "DNSNames": null, "DriverOpts": null, "EndpointID": "", "Gateway": "",
     "GlobalIPv6Address": "", "GlobalIPv6PrefixLen": 0, "GwPriority": 0, "IPAMConfig": null, "IPAddress": "",
     "IPPrefixLen": 0, "IPv6Gateway": "", "Links": null, "MacAddress": "", "NetworkID": ""
    }
   }
  },
  "OpenStdin": false,
  "StdinOnce": false,
  "Tty": false,
  "User": "",
  "Volumes": {"/data": {}},
  "WorkingDir": ""
 },
 "keep": "anon",
 "method": "POST",
 "path": "/containers/create",
 "query": [["name", "<project>-anon"]],
 "status": 201
},
{"method": "POST", "path": "/containers/<anon>/start", "query": [], "status": 204},
{
 "method": "POST",
 "path": "/containers/<anon>/attach",
 "query": [["stderr", "1"], ["stdout", "1"], ["stream", "1"]],
 "status": 101,
 "upgrade": "tcp"
},
{"method": "POST", "path": "/containers/<anon>/wait", "query": [["condition", "next-exit"]], "status": 200},
{"method": "HEAD", "path": "/_ping", "query": [], "status": 200},
{"method": "DELETE", "path": "/containers/<project>-anon", "query": [["v", "1"]], "status": 204}
]"""
)


def shaped(value: Any, names: Mapping[str, str]) -> Any:
    """Return the parsed JSON *value* with each ``<name>`` replaced by its text and each ``<id:n>`` by a hex id."""
    text = json.dumps(value)
    for name, replacement in names.items():
        text = text.replace(f"<{name}>", replacement)
    return json.loads(re.sub(r"<id:(\d+)>", lambda found: f"{int(found.group(1)):064x}", text))


class Engine:
    """A stateful stand-in for the daemon: what a create makes is found again by id or name, listed with its label
    filter and gone after its delete. It makes no decision about safety; the proxy does."""

    def __init__(self) -> None:
        self.containers: dict[str, dict[str, Any]] = {}
        self.networks: dict[str, dict[str, Any]] = {}
        self.volumes: dict[str, dict[str, Any]] = {}
        self.anonymous: dict[str, list[str]] = {}
        self._counter = 1000
        self._routes: list[tuple[str, str, Callable[..., None]]] = [
            ("GET HEAD", r"/_ping", self.ping),
            ("POST", r"/images/create", self.pull),
            ("GET", r"/images/(?P<ref>.+)/json", self.image),
            ("GET", r"/containers/json", self.list_containers),
            ("POST", r"/containers/create", self.create_container),
            ("GET", r"/containers/(?P<ref>[^/]+)/json", self.inspect_container),
            ("POST", r"/containers/(?P<ref>[^/]+)/(?P<action>start|stop|wait|attach)", self.act),
            ("DELETE", r"/containers/(?P<ref>[^/]+)", self.delete_container),
            ("GET", r"/networks", self.list_networks),
            ("POST", r"/networks/create", self.create_network),
            ("GET DELETE", r"/networks/(?P<ref>[^/]+)", self.network),
            ("GET", r"/volumes", self.list_volumes),
            ("POST", r"/volumes/create", self.create_volume),
            ("GET DELETE", r"/volumes/(?P<ref>[^/]+)", self.volume),
        ]

    def new_id(self) -> str:
        self._counter += 1
        return f"{self._counter:064x}"

    @staticmethod
    def selected(labels: Mapping[str, str] | None, seen: Seen) -> bool:
        """Whether *labels* satisfy every ``label`` filter of the request (a key, or ``key=value``)."""
        wanted = json.loads(seen.query.get("filters", ["{}"])[0]).get("label", [])
        have = labels or {}
        for entry in wanted:
            key, equals, value = entry.partition("=")
            if key not in have or (equals and have[key] != value):
                return False
        return True

    @staticmethod
    def find(objects: Mapping[str, dict[str, Any]], ref: str) -> dict[str, Any] | None:
        return next((item for item in objects.values() if ref in (item.get("Id"), item["Name"].lstrip("/"))), None)

    def handle(self, seen: Seen, conn: socket_module.socket) -> None:
        path = VERSION_PREFIX.sub("", seen.path)
        for methods, pattern, action in self._routes:
            found = re.fullmatch(pattern, path)
            if found and seen.method in methods.split(" "):
                action(seen, conn, **found.groupdict())
                return
        reply(404, {"message": f"page not found: {path}"})(seen, conn)

    def ping(self, seen: Seen, conn: socket_module.socket) -> None:
        if seen.method == "HEAD":
            conn.sendall(response_head(200, 2, "text/plain"))
        else:
            answer_with(200, b"OK")(seen, conn)

    def pull(self, seen: Seen, conn: socket_module.socket) -> None:
        answer_with(200, b'{"status": "Pulling"}\r\n{"status": "Digest"}\r\n', "application/json")(seen, conn)

    def image(self, seen: Seen, conn: socket_module.socket, ref: str) -> None:
        reply(200, {"Id": f"sha256:{1:064x}", "RepoDigests": [ref]})(seen, conn)

    def list_containers(self, seen: Seen, conn: socket_module.socket) -> None:
        listed = [
            {"Id": item["Id"], "Names": [item["Name"]], "Labels": item["Config"]["Labels"], "Mounts": item["Mounts"]}
            for item in self.containers.values()
            if self.selected(item["Config"]["Labels"], seen)
        ]
        reply(200, listed)(seen, conn)

    def create_container(self, seen: Seen, conn: socket_module.socket) -> None:
        body = json.loads(seen.body)
        identity = self.new_id()
        mounts: list[dict[str, Any]] = []
        for entry in (body.get("HostConfig") or {}).get("Binds") or []:
            source, _, rest = entry.partition(":")
            kind = "bind" if source.startswith("/") else "volume"
            mounts.append(
                {"Type": kind, "Source" if kind == "bind" else "Name": source, "Destination": rest.split(":")[0]}
            )
        for destination in body.get("Volumes") or {}:
            volume = self.new_id()
            self.volumes[volume] = {"Name": volume, "Labels": None, "Driver": "local"}
            self.anonymous.setdefault(identity, []).append(volume)
            mounts.append({"Type": "volume", "Name": volume, "Destination": destination})
        name = seen.query.get("name", [identity[:12]])[0]
        self.containers[identity] = {
            "Id": identity,
            "Name": "/" + name,
            "Config": {"Labels": body.get("Labels")},
            "HostConfig": body.get("HostConfig") or {},
            "Mounts": mounts,
        }
        reply(201, {"Id": identity, "Warnings": []})(seen, conn)

    def inspect_container(self, seen: Seen, conn: socket_module.socket, ref: str) -> None:
        document = self.find(self.containers, ref)
        if document is None:
            reply(404, {"message": "no such container"})(seen, conn)
        else:
            reply(200, document)(seen, conn)

    def act(self, seen: Seen, conn: socket_module.socket, ref: str, action: str) -> None:
        if self.find(self.containers, ref) is None:
            reply(404, {"message": "no such container"})(seen, conn)
        elif action == "wait":
            reply(200, {"StatusCode": 0, "Error": None})(seen, conn)
        elif action == "attach":
            conn.sendall(b"HTTP/1.1 101 UPGRADED\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\n")
        else:
            reply(204)(seen, conn)

    def delete_container(self, seen: Seen, conn: socket_module.socket, ref: str) -> None:
        document = self.find(self.containers, ref)
        if document is None:
            reply(404, {"message": "no such container"})(seen, conn)
            return
        del self.containers[document["Id"]]
        if seen.query.get("v") == ["1"]:
            for volume in self.anonymous.pop(document["Id"], []):
                self.volumes.pop(volume, None)
        reply(204)(seen, conn)

    def list_networks(self, seen: Seen, conn: socket_module.socket) -> None:
        reply(200, [item for item in self.networks.values() if self.selected(item["Labels"], seen)])(seen, conn)

    def create_network(self, seen: Seen, conn: socket_module.socket) -> None:
        body = json.loads(seen.body)
        identity = self.new_id()
        self.networks[identity] = {"Id": identity, "Name": body["Name"], "Labels": body.get("Labels")}
        reply(201, {"Id": identity, "Warning": ""})(seen, conn)

    def network(self, seen: Seen, conn: socket_module.socket, ref: str) -> None:
        document = self.find(self.networks, ref)
        self.answer_for(self.networks, "Id", document, seen, conn)

    def list_volumes(self, seen: Seen, conn: socket_module.socket) -> None:
        listed = [item for item in self.volumes.values() if self.selected(item["Labels"], seen)]
        reply(200, {"Volumes": listed, "Warnings": None})(seen, conn)

    def create_volume(self, seen: Seen, conn: socket_module.socket) -> None:
        body = json.loads(seen.body)
        self.volumes[body["Name"]] = {"Name": body["Name"], "Labels": body.get("Labels"), "Driver": "local"}
        reply(201, self.volumes[body["Name"]])(seen, conn)

    def volume(self, seen: Seen, conn: socket_module.socket, ref: str) -> None:
        self.answer_for(self.volumes, "Name", self.find(self.volumes, ref), seen, conn)

    @staticmethod
    def answer_for(
        objects: dict[str, dict[str, Any]],
        key: str,
        document: dict[str, Any] | None,
        seen: Seen,
        conn: socket_module.socket,
    ) -> None:
        """Answer an inspect or a delete of *document* (a 404 when it is ``None``)."""
        if document is None:
            reply(404, {"message": "no such object"})(seen, conn)
        elif seen.method == "DELETE":
            del objects[document[key]]
            reply(204)(seen, conn)
        else:
            reply(200, document)(seen, conn)


@dataclass
class Replay:
    """The requests of a recorded session played through a proxy in front of an :class:`Engine`."""

    served: Served
    engine: Engine
    names: dict[str, str]

    def play(self, step: Mapping[str, Any]) -> Answer:
        """Send the recorded request *step*, require the status that was recorded and keep the id a create returns."""
        step = shaped(step, self.names)
        pairs = [
            (name, json.dumps(value, separators=(",", ":")) if name == "filters" else value)
            for name, value in step["query"]
        ]
        target = API_PREFIX + step["path"] + (f"?{urllib.parse.urlencode(pairs)}" if pairs else "")
        headers = {"Connection": "Upgrade", "Upgrade": step["upgrade"]} if "upgrade" in step else None
        answer = self.served.call(step["method"], target, step.get("body"), headers)
        assert answer.status == step["status"], (step["method"], step["path"], answer.status, answer.body[:300])
        if "keep" in step:
            self.names[step["keep"]] = answer.json()["Id"]
        return answer

    def play_through(self, keep: str) -> None:
        """Play the steps up to and including the create that keeps the id *keep*."""
        for step in RECORDED_SESSION[: self.index_of(keep) + 1]:
            self.play(step)

    @staticmethod
    def index_of(keep: str) -> int:
        return next(index for index, step in enumerate(RECORDED_SESSION) if step.get("keep") == keep)


@pytest.fixture
def replay(world: World, caplog: pytest.LogCaptureFixture) -> Iterator[Replay]:
    caplog.set_level(logging.INFO, logger=docker_proxy.__name__)
    stand_in = FakeDaemon(isolated_state_home() / "daemon.sock")
    engine = Engine()
    stand_in.default = engine.handle
    proxy = serve(world, stand_in, SESSION, "px")
    names = {"project": "demo", "image_name": IMAGE_NAME, "digest": f"{1:064x}"}
    yield Replay(Served(world, stand_in, proxy), engine, names)
    proxy.stop()
    stand_in.close()


@pytest.mark.unit
class TestARecordedComposeSession:
    """What ``docker pull``, ``docker compose up`` and ``down -v`` and ``docker run -v /data`` sent through the proxy,
    played against a stand-in that keeps the objects they make. What a capture could not record (a bind of the
    checkout, its check at start, the BuildKit transport) is scripted here from the API reference."""

    def test_every_request_of_the_session_is_allowed_and_answered_as_it_was_recorded(
        self, replay: Replay, caplog: pytest.LogCaptureFixture
    ) -> None:
        for step in RECORDED_SESSION:
            replay.play(step)

        assert not [line for line in replay.served.warnings(caplog) if line.startswith("[DOCKER_REFUSED]")]

    def test_what_the_daemon_got_is_what_the_client_sent_with_the_session_label_added(self, replay: Replay) -> None:
        for step in RECORDED_SESSION:
            replay.play(step)

        created = [seen for seen in replay.served.daemon.forwarded if seen.method == "POST" and seen.body]
        sent = [step for step in RECORDED_SESSION if "body" in step]
        assert len(created) == len(sent) == 5
        for seen, step in zip(created, sent, strict=True):
            client = shaped(step["body"], replay.names)
            assert json.loads(seen.body) == {**client, "Labels": {**client["Labels"], LABEL: SESSION}}

    def test_every_list_the_daemon_was_asked_for_carried_the_label_of_the_session(self, replay: Replay) -> None:
        for step in RECORDED_SESSION:
            replay.play(step)
        replay.served.proxy.stop()

        lists = [
            seen
            for seen in replay.served.daemon.seen
            if seen.method == "GET" and VERSION_PREFIX.sub("", seen.path) in LIST_PATHS
        ]
        assert len(lists) >= 8
        for seen in lists:
            assert f"{LABEL}={SESSION}" in json.loads(seen.query["filters"][0])["label"]

    def test_the_down_and_the_removal_of_the_run_leave_nothing_of_the_session_behind(
        self, replay: Replay, caplog: pytest.LogCaptureFixture
    ) -> None:
        for step in RECORDED_SESSION:
            replay.play(step)

        engine = replay.engine
        assert (engine.containers, engine.networks, engine.volumes) == ({}, {}, {})
        replay.served.proxy.stop()
        assert "[DOCKER_SESSION_CLEANED] containers=0 networks=0 volumes=0" in [r.getMessage() for r in caplog.records]

    def test_a_volume_of_a_session_container_may_be_removed_and_an_unrelated_one_may_not(self, replay: Replay) -> None:
        replay.play_through("anon")
        replay.engine.volumes["stray"] = {"Name": "stray", "Labels": None, "Driver": "local"}
        anonymous = next(iter(replay.engine.anonymous.values()))[0]

        stray = replay.served.call("DELETE", f"{API_PREFIX}/volumes/stray")
        mounted = replay.served.call("DELETE", f"{API_PREFIX}/volumes/{anonymous}")

        assert (stray.status, stray.message) == (
            403,
            f"[DOCKER_REFUSED] DELETE {API_PREFIX}/volumes/stray: volume stray does not belong to this session",
        )
        assert mounted.status == 204
        assert "stray" in replay.engine.volumes

    def test_a_scripted_bind_of_the_checkout_passes_the_create_and_the_check_at_start(self, replay: Replay) -> None:
        body = shaped(RECORDED_SESSION[replay.index_of("anon")], replay.names)["body"]
        body["HostConfig"]["Binds"] = [f"{replay.served.world.checkout}:/work:ro"]

        created = replay.served.call("POST", f"{API_PREFIX}/containers/create?name=bound", body)
        started = replay.served.call("POST", f"{API_PREFIX}/containers/{created.json()['Id']}/start")

        assert (created.status, started.status) == (201, 204)

    def test_a_scripted_container_whose_bind_was_re_pointed_after_the_create_is_refused_at_start(
        self, replay: Replay
    ) -> None:
        world = replay.served.world
        source = str(world.checkout / "escape")
        identity = replay.engine.new_id()
        replay.engine.containers[identity] = {
            "Id": identity,
            "Name": "/bound",
            "Config": {"Labels": {LABEL: SESSION}},
            "HostConfig": {"Binds": [f"{source}:/work"]},
            "Mounts": [],
        }

        started = replay.served.call("POST", f"{API_PREFIX}/containers/{identity}/start")

        assert started.status == 403
        assert started.message == (
            f"[DOCKER_REFUSED] POST {API_PREFIX}/containers/{identity}/start: "
            f"bind source {source} contains or lies inside the hidden location {world.home / '.aws'}"
        )
