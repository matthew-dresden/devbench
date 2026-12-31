"""Tests for the push broker (spec 2 FR-15): request validation, secrecy and the shared operation matrix.

Every test works inside the private ``XDG_STATE_HOME`` that the suite-wide ``_isolate_push_broker`` fixture
(``tests/conftest.py``) gives it, so a staging repository or a socket never lands in the developer's real
state directory, and none reads a real token: the broker is handed a dummy built at runtime (Section 10.2
rules 1 and 8).
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import logging
import os
import socket as socket_module
import stat
import subprocess
import threading
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from test_integration.conftest import fake_token, isolated_state_home

from devbench import push_broker, secret_scan
from devbench.config import MergeStrategy
from devbench.constants import (
    BROKER_DOCKER_NAMED_SOCKET_FILE_TEMPLATE,
    BROKER_DOCKER_SOCKET_FILE_NAME,
    BROKER_GH_TIMEOUT_MAX_SECONDS,
    BROKER_KEY_HEADER,
    BROKER_REDACTION_MARKER,
    BROKER_REQUEST_TIMEOUT_SECONDS,
    BROKER_RESPONSE_GRACE_SECONDS,
    BROKER_RUN_DIR_MODE,
    BROKER_SESSION_HASH_LENGTH,
    BROKER_SOCKET_ENV_VAR,
    BROKER_SOCKET_MODE,
    BROKER_STAGING_DIR_MODE,
    SESSION_DEFAULT_NAME,
)

REPO = "org/repo-a"
TOKEN = fake_token(seed=11)
SHA = "a" * 40
#: Every variable ``git`` or ``gh`` reads a GitHub token from, and every variable that points git at another
#: repository: literal on purpose, so a name dropped from the broker's own list fails a test.
GITHUB_TOKEN_VARIABLES = ["GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"]
GIT_REDIRECT_VARIABLES = [
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
]
#: How long a test waits for a stand-in broker thread to see the client: a client that never connects fails the
#: test instead of hanging the suite in ``accept()``.
LISTENER_JOIN_TIMEOUT_SECONDS = 30


def stop_listener(thread: threading.Thread, listener: socket_module.socket) -> None:
    """Wait (bounded) for a stand-in broker's thread, close its socket, and fail if no client ever connected."""
    thread.join(timeout=LISTENER_JOIN_TIMEOUT_SECONDS)
    still_waiting = thread.is_alive()
    listener.close()
    assert not still_waiting, f"the stand-in broker did not see a client within {LISTENER_JOIN_TIMEOUT_SECONDS}s"


@pytest.fixture
def broker(tmp_path: Path) -> push_broker.Broker:
    """An in-process broker for ``org/repo-a`` holding a dummy token; the remote is never reached."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    return push_broker.Broker(
        repos={REPO: checkout},
        token=TOKEN,
        state_home=isolated_state_home(),
        workspace_root=tmp_path / "workspace",
        remote_url=lambda repo: str(tmp_path / f"{repo.replace('/', '__')}.git"),
    )


@pytest.fixture
def server(broker: push_broker.Broker, verified_scanner: MagicMock) -> Iterator[push_broker.BrokerServer]:
    """A broker serving on its Unix socket; stopped after the test."""
    running = push_broker.BrokerServer(broker)
    running.start()
    yield running
    running.stop()


def raw_request(
    running: push_broker.BrokerServer,
    method: str,
    op: str,
    *,
    key: str | None,
    body: bytes | None = None,
    headers: Mapping[str, str] | None = None,
) -> tuple[int, str]:
    """Send one request to ``/<op>`` over the broker's socket; return the status and the raw response body.

    Every response these tests read comes through here, so none can hold the token (AC-61).
    """
    sent = dict(headers or {})
    if key is not None:
        sent[BROKER_KEY_HEADER] = key
    connection = push_broker.UnixHTTPConnection(str(running.socket))
    try:
        # A broker that refuses an oversized body closes while it is still being sent; its answer is waiting.
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            connection.request(method, f"/{op}", body=body, headers=sent)
        response = connection.getresponse()
        text = response.read().decode()
    finally:
        connection.close()
    assert TOKEN not in text, "the token reached a response body"
    return response.status, text


def post(running: push_broker.BrokerServer, op: str, body: object, *, key: str | None) -> tuple[int, str]:
    """POST *body* as JSON to ``/<op>`` over the broker's socket; return the status and the raw response body."""
    return raw_request(
        running,
        "POST",
        op,
        key=key,
        body=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )


@pytest.fixture
def fake_gh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A ``gh`` first on PATH that records its argv, ``GH_TOKEN`` and working directory and prints canned output."""
    bin_dir = tmp_path / "gh-bin"
    bin_dir.mkdir()
    argv_file = tmp_path / "gh.argv"
    token_file = tmp_path / "gh.token"
    cwd_file = tmp_path / "gh.cwd"
    stdout_file = tmp_path / "gh.stdout"
    stderr_file = tmp_path / "gh.stderr"
    rc_file = tmp_path / "gh.rc"
    stdout_file.write_text("", encoding="utf-8")
    stderr_file.write_text("", encoding="utf-8")
    rc_file.write_text("0", encoding="utf-8")
    script = bin_dir / "gh"
    script.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\0' \"$@\" > '{argv_file}'\n"
        f"printf '%s' \"${{GH_TOKEN-}}\" > '{token_file}'\n"
        f"pwd -P > '{cwd_file}'\n"
        f"cat '{stdout_file}'\n"
        f"cat '{stderr_file}' >&2\n"
        f"exit \"$(cat '{rc_file}')\"\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    def argv() -> list[str]:
        return argv_file.read_text(encoding="utf-8").split("\0")[:-1]

    def set_output(stdout: str, rc: int = 0, stderr: str = "") -> None:
        stdout_file.write_text(stdout, encoding="utf-8")
        stderr_file.write_text(stderr, encoding="utf-8")
        rc_file.write_text(str(rc), encoding="utf-8")

    return SimpleNamespace(
        argv=argv,
        ran=argv_file.exists,
        token=lambda: token_file.read_text(encoding="utf-8"),
        cwd=lambda: Path(cwd_file.read_text(encoding="utf-8").strip()),
        set_output=set_output,
    )


# ---------------------------------------------------------------------------
# AC-61: authentication
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestAuthentication:
    """The broker answers 403 without the per-run key, whatever the operation."""

    @pytest.mark.parametrize("key", [None, "", "not-the-key"])
    def test_a_missing_or_wrong_key_is_403(
        self, server: push_broker.BrokerServer, caplog: pytest.LogCaptureFixture, key: str | None
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="devbench.push_broker"):
            status, body = post(server, "delete_checkpoint", {"repo": REPO, "unit_id": "E1-F1-S1-T1"}, key=key)

        assert status == 403
        assert "[BROKER_REFUSED] delete_checkpoint: missing or wrong key" in caplog.text
        assert TOKEN not in body
        assert TOKEN not in caplog.text

    def test_the_key_check_comes_before_the_operation_check(self, server: push_broker.BrokerServer) -> None:
        status, _ = post(server, "no-such-operation", {}, key="not-the-key")

        assert status == 403

    def test_every_server_run_has_its_own_random_key(
        self, broker: push_broker.Broker, verified_scanner: MagicMock
    ) -> None:
        keys = set()
        for _ in range(2):
            with push_broker.BrokerServer(broker) as running:
                keys.add(running.key)

        assert len(keys) == 2
        assert all(len(key) >= 32 for key in keys)

    def test_the_right_key_is_accepted(self, server: push_broker.BrokerServer) -> None:
        status, body = post(server, "ls_remote", {"repo": "other/repo", "patterns": []}, key=server.key)

        assert status == 400, "an unknown repo is a refusal, not an authentication failure"
        assert json.loads(body)["ok"] is False


# ---------------------------------------------------------------------------
# AC-61: validation (the same refusals through the HTTP server and in process)
# ---------------------------------------------------------------------------

PUSH = {"repo": REPO, "kind": "branch", "ref": "feature/x", "expected_sha": SHA}
GH_FIND = {"op": "find_open_pr", "params": {"repo": REPO, "branch": "feature/x"}}


def security_request(**overrides: object) -> dict[str, object]:
    """A ``gh`` request for the ``security_api`` operation: a valid allowlisted call with *overrides* applied."""
    params: dict[str, object] = {
        "repo": REPO,
        "endpoint": f"repos/{REPO}/vulnerability-alerts",
        "method": "PUT",
        "fields": {},
        **overrides,
    }
    return {"op": "security_api", "params": params}


REFUSALS = [
    pytest.param("no-such-operation", {}, "unknown operation", id="unknown-operation"),
    pytest.param("push", {**PUSH, "repo": "other/repo"}, "not configured", id="repo-not-in-repos"),
    pytest.param("push", {**PUSH, "repo": "/etc"}, "holds a path", id="repo-is-a-path"),
    pytest.param("push", {**PUSH, "repo": "../org/repo-a"}, "holds a path", id="repo-is-a-relative-path"),
    pytest.param("push", {**PUSH, "ref": "/etc/passwd"}, "holds a path", id="ref-is-a-path"),
    pytest.param("push", {**PUSH, "ref": "~/x"}, "holds a path", id="ref-is-a-home-path"),
    pytest.param("push", {**PUSH, "ref": "a/../b"}, "holds a path", id="ref-climbs"),
    pytest.param("push", {**PUSH, "ref": "bad branch"}, "branch name", id="branch-with-a-space"),
    pytest.param("push", {**PUSH, "ref": "-delete"}, "branch name", id="branch-is-an-option"),
    pytest.param("push", {**PUSH, "ref": "a//b"}, "branch name", id="branch-with-consecutive-separators"),
    pytest.param("push", {**PUSH, "kind": "mirror"}, "kind", id="unknown-kind"),
    pytest.param("push", {**PUSH, "expected_sha": "abc"}, "expected_sha", id="short-sha"),
    pytest.param("push", {**PUSH, "expected_sha": "A" * 40}, "expected_sha", id="uppercase-sha"),
    pytest.param("push", {**PUSH, "extra": "x"}, "unexpected field", id="extra-field"),
    pytest.param("push", {"repo": REPO, "kind": "branch", "ref": "x"}, "missing field", id="missing-field"),
    pytest.param("push", {**PUSH, "ref": 7}, "must be a string", id="ref-is-not-a-string"),
    pytest.param("delete_checkpoint", {"repo": REPO, "unit_id": "bad id"}, "unit id", id="checkpoint-id-with-a-space"),
    pytest.param("delete_checkpoint", {"repo": REPO, "unit_id": "-x"}, "unit id", id="checkpoint-id-is-an-option"),
    pytest.param("delete_checkpoint", {"repo": REPO, "unit_id": "a/b"}, "unit id", id="checkpoint-id-with-a-slash"),
    pytest.param("delete_checkpoint", {"repo": REPO, "unit_id": ""}, "unit id", id="checkpoint-id-is-empty"),
    pytest.param(
        "mirror_checkpoints",
        {"repo": REPO, "unit_ids": ["E1-F1-S1-T1", "x y"], "snapshot_sha": SHA},
        "unit id",
        id="mirror-with-a-bad-id",
    ),
    pytest.param(
        "mirror_checkpoints", {"repo": REPO, "unit_ids": [], "snapshot_sha": SHA}, "at least one", id="mirror-no-ids"
    ),
    pytest.param(
        "mirror_checkpoints",
        {"repo": REPO, "unit_ids": ["E1-F1-S1-T1"], "snapshot_sha": "main"},
        "snapshot_sha",
        id="mirror-sha-is-a-name",
    ),
    pytest.param(
        "mirror_checkpoints",
        {"repo": REPO, "unit_ids": "E1-F1-S1-T1", "snapshot_sha": SHA},
        "must be a list",
        id="mirror-ids-not-a-list",
    ),
    pytest.param("fetch", {"repo": REPO, "ref": "/tmp/x"}, "holds a path", id="fetch-ref-is-a-path"),
    pytest.param("fetch", {"repo": REPO, "ref": "a b"}, "branch name", id="fetch-ref-bad"),
    pytest.param("ls_remote", {"repo": REPO, "patterns": ["-x"]}, "pattern", id="ls-remote-option"),
    pytest.param("ls_remote", {"repo": REPO, "patterns": ["/etc"]}, "holds a path", id="ls-remote-path"),
    pytest.param("ls_remote", {"repo": REPO, "patterns": ["a;b"]}, "pattern", id="ls-remote-shell"),
    pytest.param("gh", {"op": "pr_merge_admin", "params": {"repo": REPO}}, "not in the table", id="gh-op-outside"),
    pytest.param(
        "gh", {"op": "find_open_pr", "params": {"repo": REPO}}, "missing parameter", id="gh-missing-parameter"
    ),
    pytest.param(
        "gh",
        {"op": "find_open_pr", "params": {"repo": REPO, "branch": "x", "state": "all"}},
        "unexpected parameter",
        id="gh-extra-parameter",
    ),
    pytest.param(
        "gh",
        {"op": "find_open_pr", "params": {"repo": REPO, "branch": "--json"}},
        "branch name",
        id="gh-branch-is-an-option",
    ),
    pytest.param(
        "gh", {"op": "find_open_pr", "params": {"repo": "other/repo", "branch": "x"}}, "not configured", id="gh-repo"
    ),
    pytest.param(
        "gh",
        {"op": "find_open_pr", "params": {"repo": REPO, "branch": "/etc/shadow"}},
        "holds a path",
        id="gh-branch-is-a-path",
    ),
    pytest.param(
        "gh", {"op": "merge_pr", "params": {"repo": REPO, "pr": 3, "strategy": "admin"}}, "strategy", id="gh-strategy"
    ),
    pytest.param(
        "gh", {"op": "merge_pr", "params": {"repo": REPO, "pr": 0, "strategy": "squash"}}, "pr", id="gh-pr-zero"
    ),
    pytest.param("gh", {"op": "pr_head_sha", "params": {"repo": REPO, "pr": "3; rm"}}, "pr", id="gh-pr-not-a-number"),
    pytest.param("gh", {"op": "check_runs", "params": {"repo": REPO, "sha": "main"}}, "sha", id="gh-sha-is-a-name"),
    pytest.param("gh", {"op": "run_log_failed", "params": {"repo": REPO, "run_id": "1a"}}, "run_id", id="gh-run-id"),
    pytest.param(
        "gh",
        {"op": "find_open_pr", "params": {"repo": REPO, "branch": "x", "timeout": 0}},
        "timeout",
        id="gh-timeout-zero",
    ),
    pytest.param(
        "gh",
        {"op": "find_open_pr", "params": {"repo": REPO, "branch": "x", "timeout": 10**9}},
        "timeout",
        id="gh-timeout-too-long",
    ),
    pytest.param("gh", {"op": "find_open_pr", "params": ["branch"]}, "must be an object", id="gh-params-not-a-dict"),
    pytest.param("gh", security_request(endpoint=f"repos/{REPO}/actions/secrets"), "allowlist", id="sec-endpoint"),
    pytest.param("gh", security_request(method="DELETE"), "allowlist", id="sec-method"),
    pytest.param("gh", security_request(method="GET"), "allowlist", id="sec-method-not-for-endpoint"),
    pytest.param(
        "gh", security_request(endpoint="repos/other/repo/vulnerability-alerts"), "allowlist", id="sec-other-repo"
    ),
    pytest.param(
        "gh",
        security_request(
            endpoint=f"repos/{REPO}/code-scanning/default-setup",
            method="PATCH",
            fields={"state": "configured", "query_suite": "default", "languages": "python"},
        ),
        "allowlist",
        id="sec-extra-field",
    ),
    pytest.param(
        "gh",
        security_request(
            endpoint=f"repos/{REPO}/code-scanning/default-setup",
            method="PATCH",
            fields={"state": "not-configured", "query_suite": "default"},
        ),
        "allowlist",
        id="sec-field-value",
    ),
    pytest.param("gh", security_request(endpoint="/etc/passwd"), "holds a path", id="sec-endpoint-is-a-path"),
    pytest.param(
        "gh",
        {"op": "security_api", "params": {"repo": REPO, "endpoint": f"repos/{REPO}"}},
        "missing parameter",
        id="sec-missing-parameter",
    ),
    pytest.param(
        "reply_review_thread",
        {"repo": REPO, "pr": 3, "thread_id": "PRRT_abc", "body": "ok"},
        "thread_id",
        id="reply-thread-not-numeric",
    ),
    pytest.param(
        "reply_review_thread",
        {"repo": REPO, "pr": -1, "thread_id": "5", "body": "ok"},
        "pr",
        id="reply-pr-negative",
    ),
    pytest.param(
        "reply_review_thread", {"repo": REPO, "pr": 3, "thread_id": "5", "body": ""}, "body", id="reply-empty-body"
    ),
    pytest.param(
        "reply_review_thread",
        {"repo": REPO, "pr": True, "thread_id": "5", "body": "ok"},
        "pr",
        id="reply-pr-is-a-bool",
    ),
    pytest.param("push", {**PUSH, "ref": "a\x00b"}, "NUL byte", id="ref-with-a-nul"),
    pytest.param(
        "reply_review_thread",
        {"repo": REPO, "pr": 3, "thread_id": "5", "body": "text\x00more"},
        "NUL byte",
        id="reply-body-with-a-nul",
    ),
    pytest.param("ls_remote", {"repo": REPO, "patterns": [1]}, "list of strings", id="ls-remote-pattern-not-text"),
    pytest.param(
        "gh", {"op": "find_open_pr", "params": {"repo": REPO, "branch": 5}}, "must be a string", id="gh-branch-int"
    ),
    pytest.param(
        "gh", {"op": "check_runs", "params": {"repo": REPO, "sha": 5}}, "must be a string", id="gh-sha-not-a-string"
    ),
    pytest.param(
        "gh",
        {"op": "create_pr", "params": {"repo": REPO, "branch": "x", "title": 5, "body": "b"}},
        "must be a string",
        id="gh-title-not-a-string",
    ),
    pytest.param(
        "gh",
        {"op": "create_pr", "params": {"repo": REPO, "branch": "x", "title": "t", "body": "b\x00"}},
        "NUL byte",
        id="gh-body-with-a-nul",
    ),
    pytest.param(
        "gh",
        {"op": "create_pr", "params": {"repo": REPO, "branch": "x", "title": "t", "body": "b", "base": "/main"}},
        "holds a path",
        id="gh-base-is-a-path",
    ),
    pytest.param(
        "gh",
        {"op": "create_pr", "params": {"repo": REPO, "branch": "x", "title": "t\x00", "body": "b"}},
        "NUL byte",
        id="gh-title-with-a-nul",
    ),
    pytest.param(
        "gh",
        {"op": "repo_default_branch", "params": {"repo": "/etc"}},
        "holds a path",
        id="gh-repo-is-a-path",
    ),
    pytest.param(
        "gh",
        security_request(extra="x"),
        "unexpected parameter",
        id="sec-unexpected-parameter",
    ),
    pytest.param("gh", security_request(endpoint=5), "must be strings", id="sec-endpoint-not-a-string"),
    pytest.param("gh", security_request(fields=["state"]), "must be strings", id="sec-fields-not-an-object"),
    pytest.param("gh", {"op": "find_open_pr", "params": {"branch": "x"}}, "missing parameter 'repo'", id="gh-no-repo"),
    pytest.param(
        "gh", {"op": "find_open_pr", "params": {"repo": 5, "branch": "x"}}, "must be a string", id="gh-repo-int"
    ),
    pytest.param(
        "gh",
        {"op": "find_open_pr", "params": {"repo": "no-slash-name", "branch": "x"}},
        "not an org/repo name",
        id="gh-repo-not-org-slash-name",
    ),
    *[
        pytest.param(
            "push",
            {**PUSH, "kind": kind, "ref": "main\n"},
            f"{'tag' if kind == 'tag' else 'branch'} name",
            id=f"push-{kind}-ref-with-a-trailing-newline",
        )
        for kind in ("branch", "tag", "lease")
    ],
    pytest.param("fetch", {"repo": REPO, "ref": "main\n"}, "branch name", id="fetch-ref-with-a-trailing-newline"),
    pytest.param(
        "gh",
        {"op": "find_open_pr", "params": {"repo": REPO, "branch": "main\n"}},
        "branch name",
        id="gh-find-open-pr-branch-with-a-trailing-newline",
    ),
    pytest.param(
        "gh",
        {"op": "create_pr", "params": {"repo": REPO, "branch": "main\n", "title": "t", "body": "b"}},
        "branch name",
        id="gh-create-pr-branch-with-a-trailing-newline",
    ),
    pytest.param(
        "gh",
        {"op": "create_pr", "params": {"repo": REPO, "branch": "x", "title": "t", "body": "b", "base": "main\n"}},
        "branch name",
        id="gh-create-pr-base-with-a-trailing-newline",
    ),
]


@pytest.mark.unit
class TestRequestValidation:
    """AC-61: 400 for every invalid request, each logging ``[BROKER_REFUSED]``; no response holds the token."""

    @pytest.mark.parametrize(("op", "body", "reason"), REFUSALS)
    def test_the_server_answers_400_and_logs_the_refusal(
        self,
        server: push_broker.BrokerServer,
        caplog: pytest.LogCaptureFixture,
        op: str,
        body: object,
        reason: str,
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="devbench.push_broker"):
            status, raw = post(server, op, body, key=server.key)

        assert status == 400
        answer = json.loads(raw)
        assert answer["ok"] is False
        assert answer["error"]["kind"] == "refused"
        assert reason in answer["error"]["message"]
        assert f"[BROKER_REFUSED] {op}: " in caplog.text
        assert TOKEN not in raw
        assert TOKEN not in caplog.text

    @pytest.mark.parametrize(("op", "body", "reason"), REFUSALS)
    def test_the_in_process_broker_refuses_the_same_requests(
        self, broker: push_broker.Broker, caplog: pytest.LogCaptureFixture, op: str, body: object, reason: str
    ) -> None:
        assert isinstance(body, dict)

        with caplog.at_level(logging.WARNING, logger="devbench.push_broker"):
            with pytest.raises(push_broker.BrokerRefused) as raised:
                broker.execute(op, body)

        assert reason in raised.value.reason
        assert raised.value.op == op
        assert f"[BROKER_REFUSED] {op}: " in caplog.text
        assert TOKEN not in str(raised.value)
        assert TOKEN not in caplog.text

    def test_a_body_that_is_not_a_json_object_is_refused(self, server: push_broker.BrokerServer) -> None:
        status, raw = post(server, "push", ["not", "an", "object"], key=server.key)

        assert status == 400
        assert "must be a JSON object" in json.loads(raw)["error"]["message"]

    def test_a_body_that_is_not_json_is_refused(self, server: push_broker.BrokerServer) -> None:
        status, raw = raw_request(server, "POST", "push", key=server.key, body=b"{not json")

        assert status == 400
        assert "not valid JSON" in json.loads(raw)["error"]["message"]

    def test_a_method_other_than_post_is_refused(self, server: push_broker.BrokerServer) -> None:
        status, _ = raw_request(server, "GET", "push", key=server.key)

        assert status == 400

    def test_a_body_over_the_size_limit_is_refused(self, server: push_broker.BrokerServer) -> None:
        with patch.object(push_broker, "BROKER_MAX_REQUEST_BYTES", 10):
            status, raw = post(
                server, "gh", {"op": "find_open_pr", "params": {"repo": REPO, "branch": "x"}}, key=server.key
            )

        assert status == 400
        assert "larger than" in json.loads(raw)["error"]["message"]


# ---------------------------------------------------------------------------
# AC-61 and AC-59: the credential
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestCredential:
    """The token is read once, held in memory, given only to the subprocess that needs it, and never returned."""

    def test_the_token_is_read_once_for_every_operation(self, fake_gh: SimpleNamespace, tmp_path: Path) -> None:
        (tmp_path / "ws").mkdir()
        with patch("devbench.push_broker.get_gh_token", return_value=TOKEN) as read_token:
            with patch.dict(push_broker.REPO_LOCAL_PATHS, {REPO: tmp_path}):
                broker = push_broker.Broker.from_environment()
                for branch in ("one", "two", "three"):
                    broker.gh("find_open_pr", {"repo": REPO, "branch": branch})

        read_token.assert_called_once_with()

    def test_the_token_reaches_the_gh_subprocess_environment_and_not_its_argv(
        self, broker: push_broker.Broker, fake_gh: SimpleNamespace
    ) -> None:
        fake_gh.set_output(f"[]\n{TOKEN}-is-not-echoed-by-the-broker\n")

        result = broker.gh("find_open_pr", {"repo": REPO, "branch": "feature/x"})

        assert fake_gh.token() == TOKEN
        assert TOKEN not in " ".join(fake_gh.argv())
        assert result[0] == 0

    def test_a_token_in_gh_output_is_redacted_from_the_response(
        self, server: push_broker.BrokerServer, fake_gh: SimpleNamespace
    ) -> None:
        fake_gh.set_output(f"echo {TOKEN}\n", rc=1)

        status, raw = post(server, "gh", GH_FIND, key=server.key)

        assert status == 200
        assert TOKEN not in raw
        assert json.loads(raw)["result"]["stdout"].startswith("echo ")

    def test_the_agent_environment_carries_the_socket_and_the_key_never_the_token(
        self, server: push_broker.BrokerServer
    ) -> None:
        environment = server.environment

        assert set(environment) == {"DEVBENCH_BROKER_SOCKET", "DEVBENCH_BROKER_KEY"}
        assert environment["DEVBENCH_BROKER_SOCKET"] == str(server.socket)
        assert environment["DEVBENCH_BROKER_KEY"] == server.key
        assert TOKEN not in " ".join(environment.values())
        assert TOKEN not in repr(server)
        assert TOKEN not in repr(server._broker)

    def test_a_missing_token_fails_the_broker_construction_loudly(self, tmp_path: Path) -> None:
        with patch("devbench.push_broker.get_gh_token", side_effect=RuntimeError("GitHub token not found")):
            with pytest.raises(RuntimeError, match="GitHub token not found"):
                push_broker.Broker.from_environment()


# ---------------------------------------------------------------------------
# The gh operation table: each devbench call site maps to its exact argv
# ---------------------------------------------------------------------------

GH_ARGV = [
    pytest.param(
        "find_open_pr",
        {"branch": "feature/x"},
        ["pr", "list", "--head", "feature/x", "--state", "open", "--json", "url", "--repo", REPO],
        id="find_open_pr",
    ),
    pytest.param(
        "list_prs_for_head",
        {"branch": "feature/x"},
        ["pr", "list", "--head", "feature/x", "--state", "all", "--json", "number,state,mergedAt,url", "--repo", REPO],
        id="list_prs_for_head",
    ),
    pytest.param(
        "list_open_prs",
        {"branch": "feature/x"},
        ["pr", "list", "--head", "feature/x", "--state", "open", "--json", "number,title", "--repo", REPO],
        id="list_open_prs",
    ),
    pytest.param(
        "create_pr",
        {"branch": "feature/x", "title": "T", "body": "B"},
        ["pr", "create", "--head", "feature/x", "--title", "T", "--body", "B", "--repo", REPO],
        id="create_pr",
    ),
    pytest.param(
        "create_pr",
        {"branch": "feature/x", "title": "T", "body": "B", "base": "main"},
        ["pr", "create", "--head", "feature/x", "--title", "T", "--body", "B", "--base", "main", "--repo", REPO],
        id="create_pr-with-base",
    ),
    pytest.param(
        "merge_pr", {"pr": 42, "strategy": "rebase"}, ["pr", "merge", "42", "--rebase", "--repo", REPO], id="merge_pr"
    ),
    pytest.param(
        "pr_checks_watch", {"pr": 42}, ["pr", "checks", "42", "--watch", "--repo", REPO], id="pr_checks_watch"
    ),
    pytest.param(
        "pr_checks_json",
        {"pr": 42},
        ["pr", "checks", "42", "--json", "name,state,link", "--repo", REPO],
        id="pr_checks_json",
    ),
    pytest.param(
        "pr_head_sha", {"pr": 42}, ["pr", "view", "42", "--json", "headRefOid", "--repo", REPO], id="pr_head_sha"
    ),
    pytest.param(
        "check_runs",
        {"sha": SHA},
        ["api", f"repos/{REPO}/commits/{SHA}/check-runs", "--paginate"],
        id="check_runs",
    ),
    pytest.param(
        "run_log_failed",
        {"run_id": "9001"},
        ["run", "view", "9001", "--log-failed", "--repo", REPO],
        id="run_log_failed",
    ),
    pytest.param(
        "pr_review_state",
        {"pr": 42},
        ["pr", "view", "42", "--json", "reviewDecision,reviews", "--repo", REPO],
        id="pr_review_state",
    ),
    pytest.param("pr_review_comments", {"pr": 42}, ["api", f"repos/{REPO}/pulls/42/comments"], id="pr_review_comments"),
    pytest.param(
        "repo_default_branch", {}, ["api", f"repos/{REPO}", "--jq", ".default_branch"], id="repo_default_branch"
    ),
    pytest.param(
        "repo_push_permission", {}, ["api", f"repos/{REPO}", "--jq", ".permissions.push"], id="repo_push_permission"
    ),
]


@pytest.mark.unit
class TestGhOperations:
    """P-61: an agent can request only what devbench already does, with the argv devbench already ran."""

    @pytest.mark.parametrize(("op", "params", "argv"), GH_ARGV)
    def test_each_operation_runs_its_exact_argv(
        self, broker: push_broker.Broker, fake_gh: SimpleNamespace, op: str, params: dict[str, object], argv: list[str]
    ) -> None:
        fake_gh.set_output("answer\n")

        rc, stdout, stderr = broker.gh(op, {"repo": REPO, **params})

        assert (rc, stdout, stderr) == (0, "answer\n", "")
        assert fake_gh.argv() == argv

    @pytest.mark.parametrize("strategy", list(MergeStrategy), ids=lambda member: member.value)
    def test_every_merge_strategy_the_configuration_defines_is_accepted(
        self, broker: push_broker.Broker, fake_gh: SimpleNamespace, strategy: MergeStrategy
    ) -> None:
        broker.gh("merge_pr", {"repo": REPO, "pr": 3, "strategy": strategy.value})

        assert fake_gh.argv() == ["pr", "merge", "3", f"--{strategy.value}", "--repo", REPO]

    def test_every_table_entry_is_covered_by_an_argv_case(self) -> None:
        covered = {case.values[0] for case in GH_ARGV}

        assert covered == set(push_broker.GH_OPERATIONS) - {"security_api"}

    def test_a_non_zero_exit_and_its_stderr_are_returned_not_raised(
        self, broker: push_broker.Broker, fake_gh: SimpleNamespace
    ) -> None:
        fake_gh.set_output("", rc=3)

        rc, _, _ = broker.gh("find_open_pr", {"repo": REPO, "branch": "x"})

        assert rc == 3

    def test_a_gh_timeout_is_passed_to_the_subprocess_and_raises_when_exceeded(
        self, broker: push_broker.Broker, fake_gh: SimpleNamespace
    ) -> None:
        import subprocess

        with patch("devbench.push_broker.subprocess.run", side_effect=subprocess.TimeoutExpired("gh", 7)) as run:
            with pytest.raises(subprocess.TimeoutExpired):
                broker.gh("pr_checks_watch", {"repo": REPO, "pr": 5, "timeout": 7})

        assert run.call_args.kwargs["timeout"] == 7

    def test_the_default_gh_timeout_is_the_configured_api_timeout(
        self, broker: push_broker.Broker, fake_gh: SimpleNamespace
    ) -> None:
        import subprocess

        from devbench.config import GH_API_TIMEOUT

        with patch(
            "devbench.push_broker.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")
        ) as run:
            broker.gh("find_open_pr", {"repo": REPO, "branch": "x"})

        assert run.call_args.kwargs["timeout"] == GH_API_TIMEOUT

    @pytest.mark.parametrize("timeout", [1, BROKER_GH_TIMEOUT_MAX_SECONDS], ids=["lowest", "ceiling"])
    def test_a_gh_timeout_at_either_bound_is_accepted(
        self, broker: push_broker.Broker, fake_gh: SimpleNamespace, timeout: int
    ) -> None:
        import subprocess

        with patch(
            "devbench.push_broker.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")
        ) as run:
            broker.gh("find_open_pr", {"repo": REPO, "branch": "x", "timeout": timeout})

        assert run.call_args.kwargs["timeout"] == timeout

    @pytest.mark.parametrize("timeout", [0, BROKER_GH_TIMEOUT_MAX_SECONDS + 1], ids=["below-lowest", "above-ceiling"])
    def test_a_gh_timeout_just_outside_the_bounds_is_refused(
        self, broker: push_broker.Broker, caplog: pytest.LogCaptureFixture, timeout: int
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="devbench.push_broker"):
            with pytest.raises(push_broker.BrokerRefused, match="timeout") as raised:
                broker.gh("find_open_pr", {"repo": REPO, "branch": "x", "timeout": timeout})

        assert str(BROKER_GH_TIMEOUT_MAX_SECONDS) in raised.value.reason
        assert "[BROKER_REFUSED] gh: " in caplog.text

    def test_pr_text_is_scanned_before_gh_pr_create_and_a_finding_blocks_it(
        self, broker: push_broker.Broker, fake_gh: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        finding = secret_scan.Finding("github-pat", None, 3, None, secret_scan.SOURCE_PR_TEXT)
        scan = MagicMock(return_value=(finding,))
        monkeypatch.setattr(secret_scan, "scan_text", scan)

        with pytest.raises(secret_scan.SecretFindings) as raised:
            broker.gh("create_pr", {"repo": REPO, "branch": "x", "title": "T", "body": f"body {TOKEN}"})

        assert raised.value.source == secret_scan.SOURCE_PR_TEXT
        scan.assert_called_once_with(f"T\n\nbody {TOKEN}", source=secret_scan.SOURCE_PR_TEXT)
        assert not fake_gh.ran(), "gh pr create must not run once the text holds a finding"
        assert TOKEN not in str(raised.value)

    def test_a_clean_pr_text_is_created(
        self, broker: push_broker.Broker, fake_gh: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(secret_scan, "scan_text", MagicMock(return_value=()))
        fake_gh.set_output("https://github.com/org/repo-a/pull/9\n")

        rc, stdout, _ = broker.gh("create_pr", {"repo": REPO, "branch": "x", "title": "T", "body": "B"})

        assert (rc, stdout.strip()) == (0, "https://github.com/org/repo-a/pull/9")


@pytest.mark.unit
class TestSecurityApi:
    """``security._gh_api`` is one allowlisted operation: fixed endpoints, methods and fields."""

    @pytest.mark.parametrize(
        ("endpoint", "method", "fields", "argv"),
        [
            pytest.param(
                f"repos/{REPO}/vulnerability-alerts",
                "PUT",
                {},
                ["api", f"repos/{REPO}/vulnerability-alerts", "-X", "PUT"],
                id="vulnerability-alerts",
            ),
            pytest.param(
                f"repos/{REPO}/automated-security-fixes",
                "PUT",
                {},
                ["api", f"repos/{REPO}/automated-security-fixes", "-X", "PUT"],
                id="automated-fixes",
            ),
            pytest.param(
                f"repos/{REPO}/code-scanning/default-setup",
                "PATCH",
                {"state": "configured", "query_suite": "default"},
                [
                    "api",
                    f"repos/{REPO}/code-scanning/default-setup",
                    "-X",
                    "PATCH",
                    "-f",
                    "state=configured",
                    "-f",
                    "query_suite=default",
                ],
                id="code-scanning",
            ),
            pytest.param(
                f"repos/{REPO}",
                "PATCH",
                {
                    "security_and_analysis[secret_scanning][status]": "enabled",
                    "security_and_analysis[secret_scanning_push_protection][status]": "enabled",
                },
                [
                    "api",
                    f"repos/{REPO}",
                    "-X",
                    "PATCH",
                    "-f",
                    "security_and_analysis[secret_scanning][status]=enabled",
                    "-f",
                    "security_and_analysis[secret_scanning_push_protection][status]=enabled",
                ],
                id="secret-scanning",
            ),
            pytest.param(
                f"repos/{REPO}/code-scanning/alerts?state=open",
                "GET",
                {},
                ["api", f"repos/{REPO}/code-scanning/alerts?state=open", "-X", "GET"],
                id="code-scanning-alerts",
            ),
            pytest.param(
                f"repos/{REPO}/dependabot/alerts?state=open",
                "GET",
                {},
                ["api", f"repos/{REPO}/dependabot/alerts?state=open", "-X", "GET"],
                id="dependabot-alerts",
            ),
            pytest.param(
                f"repos/{REPO}/secret-scanning/alerts?state=open",
                "GET",
                {},
                ["api", f"repos/{REPO}/secret-scanning/alerts?state=open", "-X", "GET"],
                id="secret-scanning-alerts",
            ),
        ],
    )
    def test_an_allowlisted_call_runs_its_exact_argv(
        self,
        broker: push_broker.Broker,
        fake_gh: SimpleNamespace,
        endpoint: str,
        method: str,
        fields: dict[str, str],
        argv: list[str],
    ) -> None:
        fake_gh.set_output("[]")

        rc, stdout = broker.security_api(REPO, endpoint, method, fields)

        assert (rc, stdout) == (0, "[]")
        assert fake_gh.argv() == argv
        assert fake_gh.token() == TOKEN


# ---------------------------------------------------------------------------
# AC-59: the lifecycle of the server that `devbench start` hosts
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestServerLifecycle:
    """The socket, its modes, the scanner check at start, and the log lines."""

    def test_the_socket_lives_under_the_state_home_run_directory(
        self, broker: push_broker.Broker, tmp_path: Path
    ) -> None:
        workspace_hash = push_broker.workspace_hash(tmp_path / "workspace")

        running = push_broker.BrokerServer(broker)

        assert running.socket == isolated_state_home() / "devbench" / "run" / workspace_hash / "broker.sock"
        assert len(workspace_hash) == 16

    def test_a_named_session_gets_its_own_socket_in_the_same_directory(
        self, broker: push_broker.Broker, verified_scanner: MagicMock
    ) -> None:
        default = push_broker.BrokerServer(broker)
        named = push_broker.BrokerServer(broker, session="second")
        other = push_broker.BrokerServer(broker, session="third")

        assert named.socket.parent == default.socket.parent
        assert len({default.socket, named.socket, other.socket}) == 3
        assert named.socket.name.startswith("broker-")
        assert named.socket.suffix == ".sock"

    def test_the_socket_is_owner_only_in_a_directory_others_cannot_write(
        self, server: push_broker.BrokerServer
    ) -> None:
        assert stat.S_IMODE(server.socket.stat().st_mode) == 0o600
        run_dir_mode = stat.S_IMODE(server.socket.parent.stat().st_mode)
        assert run_dir_mode & 0o022 == 0, "agents may read the run directory but not write it"
        assert run_dir_mode & 0o044 != 0, "agents must be able to read the run directory"

    def test_start_verifies_the_scanner_once_and_logs_the_socket(
        self, broker: push_broker.Broker, verified_scanner: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger="devbench.push_broker"):
            with push_broker.BrokerServer(broker) as running:
                socket_path = running.socket

        verified_scanner.assert_called_once_with()
        assert f"[BROKER_STARTED] {socket_path}" in caplog.text
        assert "[BROKER_STOPPED]" in caplog.text
        assert caplog.text.index("[BROKER_STARTED]") < caplog.text.index("[BROKER_STOPPED]")

    def test_an_unusable_scanner_stops_the_start_and_leaves_no_socket(
        self, broker: push_broker.Broker, verified_scanner: MagicMock
    ) -> None:
        verified_scanner.side_effect = secret_scan.SecretScanUnavailable("no gitleaks")
        running = push_broker.BrokerServer(broker)

        with pytest.raises(secret_scan.SecretScanUnavailable, match="no gitleaks"):
            running.start()

        assert not running.socket.exists()

    def test_stop_removes_the_socket_and_is_idempotent(
        self, broker: push_broker.Broker, verified_scanner: MagicMock
    ) -> None:
        running = push_broker.BrokerServer(broker)
        running.start()
        assert running.socket.exists()

        running.stop()
        running.stop()

        assert not running.socket.exists()

    def test_a_stale_socket_file_from_a_crashed_run_is_replaced(
        self, broker: push_broker.Broker, verified_scanner: MagicMock
    ) -> None:
        running = push_broker.BrokerServer(broker)
        running.socket.parent.mkdir(parents=True, exist_ok=True)
        running.socket.write_text("stale", encoding="utf-8")

        with running:
            assert running.socket.is_socket()

    def test_a_live_broker_on_the_same_socket_is_refused(
        self, broker: push_broker.Broker, server: push_broker.BrokerServer
    ) -> None:
        second = push_broker.BrokerServer(broker)

        with pytest.raises(RuntimeError, match="already serving"):
            second.start()

        assert server.socket.is_socket(), "the running broker keeps its socket"

    def test_starting_twice_is_refused(self, server: push_broker.BrokerServer) -> None:
        with pytest.raises(RuntimeError, match="already started"):
            server.start()

    @staticmethod
    def _with_umask(mask: int, action: Callable[[], object]) -> None:
        previous = os.umask(mask)
        try:
            action()
        finally:
            os.umask(previous)

    @pytest.mark.parametrize("mask", [0o000, 0o022, 0o077])
    def test_a_created_run_directory_has_the_documented_mode_narrowed_by_the_umask(
        self, broker: push_broker.Broker, verified_scanner: MagicMock, mask: int
    ) -> None:
        running = push_broker.BrokerServer(broker)

        self._with_umask(mask, running.start)
        running.stop()

        assert stat.S_IMODE(running.socket.parent.stat().st_mode) == BROKER_RUN_DIR_MODE & ~mask

    def test_a_run_directory_that_already_exists_is_left_as_it_was_found(
        self, broker: push_broker.Broker, verified_scanner: MagicMock
    ) -> None:
        running = push_broker.BrokerServer(broker)
        running.socket.parent.mkdir(parents=True)
        running.socket.parent.chmod(0o700)

        with running:
            pass

        assert stat.S_IMODE(running.socket.parent.stat().st_mode) == 0o700

    def test_the_staging_root_is_created_private_whatever_the_umask(self, broker: push_broker.Broker) -> None:
        self._with_umask(0o000, broker._working_directory)

        root = push_broker.staging_root(broker.state_home, broker.workspace_root)
        assert stat.S_IMODE(root.stat().st_mode) == BROKER_STAGING_DIR_MODE

    def test_a_staging_root_that_already_exists_is_left_as_it_was_found(self, broker: push_broker.Broker) -> None:
        root = push_broker.staging_root(broker.state_home, broker.workspace_root)
        root.mkdir(parents=True)
        root.chmod(0o750)

        broker._working_directory()

        assert stat.S_IMODE(root.stat().st_mode) == 0o750

    def test_a_state_home_below_a_regular_file_fails_the_start_with_a_runtime_error(
        self, tmp_path: Path, verified_scanner: MagicMock
    ) -> None:
        blocker = tmp_path / "not-a-directory"
        blocker.write_text("x", encoding="utf-8")
        broker = push_broker.Broker(
            repos={REPO: tmp_path},
            token=TOKEN,
            state_home=blocker / "state",
            workspace_root=tmp_path,
            remote_url=lambda repo: repo,
        )

        with pytest.raises(RuntimeError, match="cannot prepare the broker run directory"):
            push_broker.BrokerServer(broker).start()

    def test_a_stale_socket_that_cannot_be_cleared_fails_the_start_with_a_runtime_error(
        self, broker: push_broker.Broker, verified_scanner: MagicMock
    ) -> None:
        running = push_broker.BrokerServer(broker)
        running.socket.mkdir(parents=True)

        with pytest.raises(RuntimeError, match="cannot prepare the broker run directory"):
            running.start()

    def test_a_socket_path_too_long_for_the_platform_fails_with_the_fix(
        self, tmp_path: Path, verified_scanner: MagicMock
    ) -> None:
        deep = tmp_path / ("d" * 60) / ("e" * 60) / ("f" * 60)
        broker = push_broker.Broker(
            repos={REPO: tmp_path},
            token=TOKEN,
            state_home=deep,
            workspace_root=tmp_path,
            remote_url=lambda repo: repo,
        )

        with pytest.raises(RuntimeError, match="XDG_STATE_HOME") as raised:
            push_broker.BrokerServer(broker).start()

        assert "shorter directory" in str(raised.value)
        assert "writable" not in str(raised.value)

    def test_a_bind_that_fails_for_another_reason_names_a_writable_local_directory_not_the_path_length(
        self, broker: push_broker.Broker, verified_scanner: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            push_broker, "_BrokerHTTPServer", MagicMock(side_effect=PermissionError(errno.EACCES, "Permission denied"))
        )

        with pytest.raises(RuntimeError, match="XDG_STATE_HOME") as raised:
            push_broker.BrokerServer(broker).start()

        assert "Permission denied" in str(raised.value)
        assert "writable directory on a local filesystem" in str(raised.value)
        assert "shorter" not in str(raised.value)


@pytest.mark.unit
class TestStateLocations:
    """The state home follows ``XDG_STATE_HOME`` and defaults to ``~/.local/state``."""

    def test_state_home_honours_xdg_state_home(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))

        assert push_broker.state_home() == tmp_path

    def test_state_home_defaults_to_local_state_under_home(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("XDG_STATE_HOME", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))

        assert push_broker.state_home() == tmp_path / ".local" / "state"

    def test_a_relative_xdg_state_home_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("XDG_STATE_HOME", "relative/state")

        with pytest.raises(RuntimeError, match="absolute"):
            push_broker.state_home()

    def test_the_staging_repository_path_names_the_org_and_repo(self, tmp_path: Path) -> None:
        root = push_broker.staging_root(tmp_path, tmp_path / "ws")

        assert root == tmp_path / "devbench" / "push-staging" / push_broker.workspace_hash(tmp_path / "ws")
        assert push_broker.staging_path(root, REPO) == root / "org__repo-a.git"

    def test_the_workspace_hash_differs_per_workspace_and_is_stable(self, tmp_path: Path) -> None:
        first = push_broker.workspace_hash(tmp_path / "a")

        assert first == push_broker.workspace_hash(tmp_path / "a")
        assert first != push_broker.workspace_hash(tmp_path / "b")


# ---------------------------------------------------------------------------
# AC-60 and AC-65: the client a process gets, and the operations both clients share
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestClientSelection:
    """``client()`` returns the HTTP client in an agent session and the in-process broker everywhere else."""

    def test_with_no_socket_variable_the_in_process_broker_runs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(BROKER_SOCKET_ENV_VAR, raising=False)

        with patch("devbench.push_broker.get_gh_token", return_value=TOKEN):
            chosen = push_broker.client()

        assert isinstance(chosen, push_broker.Broker)

    def test_an_empty_socket_variable_counts_as_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(BROKER_SOCKET_ENV_VAR, "")

        with patch("devbench.push_broker.get_gh_token", return_value=TOKEN):
            assert isinstance(push_broker.client(), push_broker.Broker)

    def test_with_the_socket_and_the_key_set_the_http_client_is_returned(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(BROKER_SOCKET_ENV_VAR, str(tmp_path / "x.sock"))
        monkeypatch.setenv("DEVBENCH_BROKER_KEY", "a-key")

        chosen = push_broker.client()

        assert isinstance(chosen, push_broker.RemoteBroker)

    def test_the_socket_without_a_key_is_unavailable_not_a_fallback(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(BROKER_SOCKET_ENV_VAR, str(tmp_path / "x.sock"))
        monkeypatch.delenv("DEVBENCH_BROKER_KEY", raising=False)

        with pytest.raises(push_broker.BrokerUnavailable, match="DEVBENCH_BROKER_KEY is not set"):
            push_broker.client()

    def test_the_in_process_client_never_reads_the_socket_variable_of_another_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Inside ``devbench start`` the variable is absent from the process: only agents receive it."""
        monkeypatch.delenv(BROKER_SOCKET_ENV_VAR, raising=False)
        with patch("devbench.push_broker.get_gh_token", return_value=TOKEN) as read_token:
            push_broker.client()

        read_token.assert_called_once_with()


@pytest.mark.unit
class TestBrokerUnavailable:
    """An unreachable broker is an error with no fallback, and no best-effort wrapper can swallow it."""

    def test_the_error_is_not_a_runtime_value_or_os_error(self) -> None:
        for forbidden in (RuntimeError, ValueError, OSError):
            assert not issubclass(push_broker.BrokerUnavailable, forbidden)
            assert not issubclass(push_broker.BrokerRefused, forbidden)
        assert issubclass(push_broker.BrokerUnavailable, push_broker.BrokerError)

    @pytest.mark.parametrize(
        "call",
        [
            pytest.param(lambda c: c.push(REPO, "branch", "x", SHA), id="push"),
            pytest.param(lambda c: c.mirror_checkpoints(REPO, ["E1-F1-S1-T1"], SHA), id="mirror_checkpoints"),
            pytest.param(lambda c: c.delete_checkpoint(REPO, "E1-F1-S1-T1"), id="delete_checkpoint"),
            pytest.param(lambda c: c.fetch(REPO, "*"), id="fetch"),
            pytest.param(lambda c: c.ls_remote(REPO, []), id="ls_remote"),
            pytest.param(lambda c: c.gh("find_open_pr", {"repo": REPO, "branch": "x"}), id="gh"),
            pytest.param(lambda c: c.reply_review_thread(REPO, 3, "5", "ok"), id="reply_review_thread"),
        ],
    )
    def test_every_operation_reports_the_socket_when_nothing_listens(
        self, call: Callable[[push_broker.RemoteBroker], object]
    ) -> None:
        dead = isolated_state_home() / "dead.sock"
        unreachable = push_broker.RemoteBroker(str(dead), "key")

        with pytest.raises(push_broker.BrokerUnavailable) as raised:
            call(unreachable)

        assert f"[BROKER_UNAVAILABLE] {dead}" in str(raised.value)
        assert raised.value.socket == str(dead)

    def test_a_socket_file_nobody_serves_is_unavailable(self) -> None:
        stale = isolated_state_home() / "stale.sock"
        listener = socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM)
        listener.bind(str(stale))
        listener.close()

        with pytest.raises(push_broker.BrokerUnavailable):
            push_broker.RemoteBroker(str(stale), "key").ls_remote(REPO, [])

    def test_a_peer_that_closes_without_answering_is_unavailable(self) -> None:
        path = isolated_state_home() / "mute.sock"
        listener = socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM)
        listener.bind(str(path))
        listener.listen(1)

        def accept_and_close() -> None:
            connection, _ = listener.accept()
            connection.close()

        thread = threading.Thread(target=accept_and_close, daemon=True)
        thread.start()
        try:
            with pytest.raises(push_broker.BrokerUnavailable):
                push_broker.RemoteBroker(str(path), "key").ls_remote(REPO, [])
        finally:
            stop_listener(thread, listener)

    def test_an_answer_that_is_not_json_is_unavailable(self) -> None:
        path = isolated_state_home() / "garbled.sock"
        listener = socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM)
        listener.bind(str(path))
        listener.listen(1)

        def answer_garbage() -> None:
            connection, _ = listener.accept()
            connection.recv(65536)
            connection.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 8\r\n\r\nnot json")
            connection.close()

        thread = threading.Thread(target=answer_garbage, daemon=True)
        thread.start()
        try:
            with pytest.raises(push_broker.BrokerUnavailable, match="not valid JSON"):
                push_broker.RemoteBroker(str(path), "key").ls_remote(REPO, [])
        finally:
            stop_listener(thread, listener)

    @pytest.mark.parametrize("answer", [b"[1, 2]", b'{"ok": true, "result": null}'])
    def test_an_answer_of_the_wrong_shape_is_unavailable_or_empty(self, answer: bytes) -> None:
        path = isolated_state_home() / "shape.sock"
        listener = socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM)
        listener.bind(str(path))
        listener.listen(1)

        def reply() -> None:
            connection, _ = listener.accept()
            connection.recv(65536)
            connection.sendall(
                b"HTTP/1.0 200 OK\r\nContent-Length: " + str(len(answer)).encode() + b"\r\n\r\n" + answer
            )
            connection.close()

        thread = threading.Thread(target=reply, daemon=True)
        thread.start()
        try:
            remote = push_broker.RemoteBroker(str(path), "key")
            if answer.startswith(b"["):
                with pytest.raises(push_broker.BrokerUnavailable, match="not a JSON object"):
                    remote.delete_checkpoint(REPO, "E1-F1-S1-T1")
            else:
                with pytest.raises(push_broker.BrokerUnavailable, match="no result"):
                    remote.gh("find_open_pr", {"repo": REPO, "branch": "x"})
        finally:
            stop_listener(thread, listener)

    def test_a_long_gh_timeout_extends_the_client_deadline_past_the_request_timeout(self) -> None:
        remote = push_broker.RemoteBroker("/nowhere.sock", "key")
        seen: list[float] = []

        def record(_op: str, _request: object, deadline: float) -> tuple[int, bytes]:
            seen.append(deadline)
            return 200, b'{"ok": true, "result": {"returncode": 0, "stdout": "", "stderr": ""}}'

        with patch.object(remote, "_post", side_effect=record):
            remote.gh("pr_checks_watch", {"repo": REPO, "pr": 1, "timeout": BROKER_REQUEST_TIMEOUT_SECONDS + 100})
            remote.gh("find_open_pr", {"repo": REPO, "branch": "x"})

        assert seen == [
            BROKER_REQUEST_TIMEOUT_SECONDS + 100 + BROKER_RESPONSE_GRACE_SECONDS,
            BROKER_REQUEST_TIMEOUT_SECONDS,
        ]


#: Free text of a pull request that happens to look like a path: it must be scanned and created, never refused.
PATH_LIKE_PR_TEXT = [
    pytest.param("/api route fix", "plain body", id="title-absolute"),
    pytest.param("~/.config handling", "plain body", id="title-home"),
    pytest.param("./run.sh fails", "plain body", id="title-relative"),
    pytest.param("plain title", "/etc/hosts is not read", id="body-absolute"),
    pytest.param("plain title", "./scripts/run.sh now exits 1", id="body-relative"),
    pytest.param("plain title", "Normalises src/../lib imports", id="body-climbing"),
]

#: Name fields (branch, base, repo, security endpoint) that hold a path: refused, free text or not.
PATH_VALUED_NAMES = [
    pytest.param("create_pr", {"branch": "/etc/shadow", "title": "/T", "body": "~/B"}, id="create-pr-branch"),
    pytest.param("create_pr", {"branch": "x", "title": "T", "body": "B", "base": "../main"}, id="create-pr-base"),
    pytest.param("find_open_pr", {"branch": "~/x"}, id="find-open-pr-branch"),
    pytest.param("repo_default_branch", {"repo": "/etc"}, id="repo"),
    pytest.param("security_api", {"endpoint": "/etc/passwd", "method": "PUT", "fields": {}}, id="security-endpoint"),
]


@pytest.fixture(params=["in-process", "remote"])
def operations(
    request: pytest.FixtureRequest, broker: push_broker.Broker, verified_scanner: MagicMock
) -> Iterator[push_broker.BrokerOperations]:
    """The same broker reached the two ways: in process, and over HTTP on its Unix socket (AC-65)."""
    if request.param == "in-process":
        yield broker
        return
    with push_broker.BrokerServer(broker) as running:
        yield push_broker.RemoteBroker(str(running.socket), running.key)


@pytest.mark.unit
class TestSharedOperationMatrix:
    """One matrix of operations and outcomes, run against both clients: identical refusal and failure behavior."""

    def test_a_refusal_raises_the_same_error_with_the_op_and_reason(
        self, operations: push_broker.BrokerOperations
    ) -> None:
        with pytest.raises(push_broker.BrokerRefused) as raised:
            operations.delete_checkpoint(REPO, "bad id")

        assert raised.value.op == "delete_checkpoint"
        assert "unit id" in raised.value.reason
        assert raised.value.status == 400
        assert str(raised.value).startswith("[BROKER_REFUSED] delete_checkpoint: ")

    def test_an_unknown_repo_is_refused(self, operations: push_broker.BrokerOperations) -> None:
        with pytest.raises(push_broker.BrokerRefused, match="not configured"):
            operations.ls_remote("other/repo", [])

    def test_a_gh_operation_returns_its_exit_code_output_and_error_text(
        self, operations: push_broker.BrokerOperations, fake_gh: SimpleNamespace
    ) -> None:
        fake_gh.set_output('[{"url": "https://github.com/org/repo-a/pull/4"}]')

        result = operations.gh("find_open_pr", {"repo": REPO, "branch": "feature/x"})

        assert result == (0, '[{"url": "https://github.com/org/repo-a/pull/4"}]', "")
        assert fake_gh.argv()[:4] == ["pr", "list", "--head", "feature/x"]

    def test_a_gh_failure_is_returned_not_raised(
        self, operations: push_broker.BrokerOperations, fake_gh: SimpleNamespace
    ) -> None:
        fake_gh.set_output("", rc=1)

        returncode, _, _ = operations.gh("pr_head_sha", {"repo": REPO, "pr": 7})

        assert returncode == 1

    def test_a_gh_timeout_raises_timeout_expired(
        self, operations: push_broker.BrokerOperations, fake_gh: SimpleNamespace
    ) -> None:
        import subprocess

        with patch("devbench.push_broker.subprocess.run", side_effect=subprocess.TimeoutExpired("gh", 9)):
            with pytest.raises(subprocess.TimeoutExpired) as raised:
                operations.gh("pr_checks_watch", {"repo": REPO, "pr": 7, "timeout": 9})

        assert raised.value.timeout == 9

    def test_a_missing_gh_binary_is_a_runtime_error(
        self, operations: push_broker.BrokerOperations, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with patch("devbench.push_broker.subprocess.run", side_effect=FileNotFoundError("gh")):
            with pytest.raises(RuntimeError, match="gh is not installed"):
                operations.gh("find_open_pr", {"repo": REPO, "branch": "x"})

    def test_a_secret_in_pr_text_raises_the_same_findings(
        self, operations: push_broker.BrokerOperations, fake_gh: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        found = secret_scan.Finding("github-pat", None, 4, None, secret_scan.SOURCE_PR_TEXT)
        monkeypatch.setattr(secret_scan, "scan_text", MagicMock(return_value=(found,)))

        with pytest.raises(secret_scan.SecretFindings) as raised:
            operations.gh("create_pr", {"repo": REPO, "branch": "x", "title": "T", "body": f"b {TOKEN}"})

        assert raised.value.findings == (found,)
        assert raised.value.source == secret_scan.SOURCE_PR_TEXT
        assert TOKEN not in str(raised.value)
        assert not fake_gh.ran()

    @pytest.mark.parametrize(("title", "body"), PATH_LIKE_PR_TEXT)
    def test_pr_text_that_looks_like_a_path_is_scanned_and_created(
        self,
        operations: push_broker.BrokerOperations,
        fake_gh: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        title: str,
        body: str,
    ) -> None:
        """A title or body is free text: only names are refused for looking like a path."""
        scan = MagicMock(return_value=())
        monkeypatch.setattr(secret_scan, "scan_text", scan)

        returncode, _, _ = operations.gh("create_pr", {"repo": REPO, "branch": "x", "title": title, "body": body})

        assert returncode == 0
        scan.assert_called_once_with(f"{title}\n\n{body}", source=secret_scan.SOURCE_PR_TEXT)
        assert fake_gh.argv() == ["pr", "create", "--head", "x", "--title", title, "--body", body, "--repo", REPO]

    @pytest.mark.parametrize(("op", "params"), PATH_VALUED_NAMES)
    def test_a_path_in_a_name_field_is_refused_whatever_the_free_text_beside_it(
        self, operations: push_broker.BrokerOperations, fake_gh: SimpleNamespace, op: str, params: dict[str, object]
    ) -> None:
        with pytest.raises(push_broker.BrokerRefused, match="holds a path"):
            operations.gh(op, {"repo": REPO, **params})

        assert not fake_gh.ran()

    @pytest.mark.parametrize(
        ("raised_by_scanner", "expected"),
        [
            pytest.param(secret_scan.SecretScanError("count mismatch"), secret_scan.SecretScanError, id="error"),
            pytest.param(
                secret_scan.SecretScanUnavailable("no gitleaks"), secret_scan.SecretScanUnavailable, id="unavailable"
            ),
        ],
    )
    def test_a_scanner_problem_keeps_its_type_and_message(
        self,
        operations: push_broker.BrokerOperations,
        fake_gh: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        raised_by_scanner: Exception,
        expected: type[Exception],
    ) -> None:
        monkeypatch.setattr(secret_scan, "scan_text", MagicMock(side_effect=raised_by_scanner))

        with pytest.raises(expected) as raised:
            operations.gh("create_pr", {"repo": REPO, "branch": "x", "title": "T", "body": "B"})

        assert str(raised.value) == str(raised_by_scanner)

    def test_a_reply_posts_through_gh_after_the_scan(
        self, operations: push_broker.BrokerOperations, fake_gh: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scan = MagicMock(return_value=())
        monkeypatch.setattr(secret_scan, "scan_text", scan)

        operations.reply_review_thread(REPO, 12, "345", "Thanks, fixed in the next push.")

        scan.assert_called_once_with("Thanks, fixed in the next push.", source=secret_scan.SOURCE_PR_TEXT)
        assert fake_gh.argv() == [
            "api",
            f"repos/{REPO}/pulls/12/comments/345/replies",
            "-X",
            "POST",
            "-f",
            "body=Thanks, fixed in the next push.",
        ]
        assert fake_gh.token() == TOKEN

    def test_a_reply_with_a_secret_posts_nothing(
        self, operations: push_broker.BrokerOperations, fake_gh: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        found = secret_scan.Finding("github-pat", None, 1, None, secret_scan.SOURCE_PR_TEXT)
        monkeypatch.setattr(secret_scan, "scan_text", MagicMock(return_value=(found,)))

        with pytest.raises(secret_scan.SecretFindings):
            operations.reply_review_thread(REPO, 12, "345", f"leaked {TOKEN}")

        assert not fake_gh.ran()

    def test_a_failed_reply_is_a_runtime_error_without_the_token(
        self, operations: push_broker.BrokerOperations, fake_gh: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(secret_scan, "scan_text", MagicMock(return_value=()))
        fake_gh.set_output("", rc=1, stderr=f"HTTP 404 {TOKEN}")

        with pytest.raises(RuntimeError, match="Failed to reply on review thread 345 of PR #12") as raised:
            operations.reply_review_thread(REPO, 12, "345", "ok")

        assert TOKEN not in str(raised.value)

    def test_a_token_printed_to_gh_stderr_is_redacted(
        self, operations: push_broker.BrokerOperations, fake_gh: SimpleNamespace
    ) -> None:
        fake_gh.set_output("", rc=1, stderr=f"HTTP 401 for token {TOKEN}")

        returncode, _, stderr = operations.gh("find_open_pr", {"repo": REPO, "branch": "x"})

        assert returncode == 1
        assert stderr == f"HTTP 401 for token {BROKER_REDACTION_MARKER}"

    def test_gh_runs_in_the_broker_s_staging_root_never_in_a_checkout(
        self, operations: push_broker.BrokerOperations, broker: push_broker.Broker, fake_gh: SimpleNamespace
    ) -> None:
        operations.gh("find_open_pr", {"repo": REPO, "branch": "x"})

        assert fake_gh.cwd() == push_broker.staging_root(broker.state_home, broker.workspace_root).resolve()

    def test_the_security_call_returns_its_exit_code_and_output(
        self, operations: push_broker.BrokerOperations, fake_gh: SimpleNamespace
    ) -> None:
        fake_gh.set_output("[]")

        result = operations.security_api(REPO, f"repos/{REPO}/dependabot/alerts?state=open", "GET", {})

        assert result == (0, "[]")

    def test_the_token_never_appears_in_anything_a_client_sees(
        self, operations: push_broker.BrokerOperations, fake_gh: SimpleNamespace
    ) -> None:
        fake_gh.set_output(f"out {TOKEN}", rc=2)

        result = operations.gh("find_open_pr", {"repo": REPO, "branch": "x"})
        with pytest.raises(push_broker.BrokerRefused) as refused:
            operations.gh("no-such-op", {"repo": REPO})

        assert TOKEN not in repr(result)
        assert TOKEN not in str(refused.value)


# ---------------------------------------------------------------------------
# AC-61: a refusal never echoes request text that could forge a log line (CWE-117) or flood the log
# ---------------------------------------------------------------------------

FORGED_AUDIT_TAG = "[BROKER_STARTED] /forged/socket"
SECURITY_ENDPOINT = f"repos/{REPO}/vulnerability-alerts"

#: Each place a refusal reason echoes request-supplied text: a function that sends *text* there and is refused.
ECHOING_REQUESTS = [
    pytest.param(lambda ops, text: ops.security_api(REPO, SECURITY_ENDPOINT, text, {}), id="security-method"),
    pytest.param(lambda ops, text: ops.security_api(REPO, text, "PUT", {}), id="security-endpoint"),
    pytest.param(
        lambda ops, text: ops.security_api(REPO, SECURITY_ENDPOINT, "PUT", {text: "x"}), id="security-field-name"
    ),
    pytest.param(lambda ops, text: ops.gh(text, {"repo": REPO}), id="gh-op-name"),
    pytest.param(
        lambda ops, text: ops.gh("find_open_pr", {"repo": REPO, "branch": "x", text: 1}), id="gh-parameter-name"
    ),
    pytest.param(
        lambda ops, text: ops.gh("find_open_pr", {"repo": REPO, "branch": "x", text: "/etc/passwd"}),
        id="gh-path-valued-parameter-name",
    ),
    pytest.param(lambda ops, text: ops._call("push", {**PUSH, text: "x"}), id="unexpected-field-name"),
    pytest.param(lambda ops, text: ops.delete_checkpoint(REPO, f"-{text}"), id="unit-id"),
    pytest.param(lambda ops, text: ops.ls_remote(f"org/{text}", []), id="repo"),
]

#: What ``str.splitlines`` (and so a log reader) treats as the end of a line, beyond a plain newline.
LINE_BREAKS = [
    pytest.param("\n", id="newline"),
    pytest.param("\r\n", id="carriage-return-newline"),
    pytest.param("\u2028", id="line-separator"),
]

#: Longer than any reason may be once the echoed text is capped, and well under it once it is not.
REASON_CAP_CHARS = 500


@pytest.mark.unit
class TestRefusalReasonsAreLogSafe:
    """The reason is logged at WARNING and echoed to the caller: request text in it is escaped and bounded."""

    @pytest.mark.parametrize("send", ECHOING_REQUESTS)
    @pytest.mark.parametrize("line_break", LINE_BREAKS)
    def test_a_line_break_and_a_fake_audit_tag_in_request_text_yield_one_log_record_of_one_line(
        self,
        operations: push_broker.BrokerOperations,
        caplog: pytest.LogCaptureFixture,
        send: Callable[[push_broker.BrokerOperations, str], object],
        line_break: str,
    ) -> None:
        text = f"repos/{REPO}{line_break}{FORGED_AUDIT_TAG}"

        with caplog.at_level(logging.WARNING, logger="devbench.push_broker"):
            with pytest.raises(push_broker.BrokerRefused) as raised:
                send(operations, text)

        logged = [record.getMessage() for record in caplog.records if record.name == "devbench.push_broker"]
        assert len(logged) == 1
        assert logged[0].startswith("[BROKER_REFUSED] ")
        for rendered in (logged[0], raised.value.reason, str(raised.value)):
            assert len(rendered.splitlines()) == 1, rendered

    @pytest.mark.parametrize("send", ECHOING_REQUESTS)
    def test_a_long_request_text_is_capped_in_the_reason_and_the_log(
        self,
        operations: push_broker.BrokerOperations,
        caplog: pytest.LogCaptureFixture,
        send: Callable[[push_broker.BrokerOperations, str], object],
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="devbench.push_broker"):
            with pytest.raises(push_broker.BrokerRefused) as raised:
                send(operations, "x" * 10_000)

        logged = [record.getMessage() for record in caplog.records if record.name == "devbench.push_broker"]
        assert len(raised.value.reason) < REASON_CAP_CHARS
        assert len(logged) == 1
        assert len(logged[0]) < REASON_CAP_CHARS


# ---------------------------------------------------------------------------
# The remote git commands the broker runs: the token reaches git only through its environment
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestRemoteGitCommands:
    """#332 AC-9 to AC-11, now the broker's: a remote command authenticates on ``GH_TOKEN`` in its environment."""

    def test_a_remote_command_carries_the_token_in_its_environment_only(self, broker: push_broker.Broker) -> None:
        argv, env = broker._git_invocation(["ls-remote", "origin"], remote=True)

        assert env["GH_TOKEN"] == TOKEN
        assert all(TOKEN not in part for part in argv), f"token leaked into argv: {argv}"
        assert env["GIT_TERMINAL_PROMPT"] == "0"

    @pytest.fixture
    def exported_tokens(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The operator has exported every variable a GitHub token can come from, each with its own value."""
        for name in GITHUB_TOKEN_VARIABLES:
            monkeypatch.setenv(name, f"exported-{name}")

    @pytest.mark.parametrize("name", GITHUB_TOKEN_VARIABLES)
    def test_a_local_command_inherits_no_exported_github_token(
        self, broker: push_broker.Broker, exported_tokens: None, name: str
    ) -> None:
        argv, env = broker._git_invocation(["rev-parse", "HEAD"], remote=False)

        assert argv == ["git", "rev-parse", "HEAD"]
        assert sorted(set(env) & {name}) == []
        assert [key for key, value in env.items() if TOKEN in value] == []

    def test_a_remote_command_carries_the_brokers_token_whatever_is_exported(
        self, broker: push_broker.Broker, exported_tokens: None
    ) -> None:
        _, env = broker._git_invocation(["ls-remote", "origin"], remote=True)

        assert env["GH_TOKEN"] == TOKEN

    @pytest.mark.parametrize("name", GIT_REDIRECT_VARIABLES)
    @pytest.mark.parametrize("remote", [False, True], ids=["local", "remote"])
    def test_a_variable_that_redirects_git_to_another_repository_is_not_passed(
        self, broker: push_broker.Broker, monkeypatch: pytest.MonkeyPatch, name: str, remote: bool
    ) -> None:
        monkeypatch.setenv(name, "/elsewhere")

        _, env = broker._git_invocation(["status"], remote=remote)

        assert sorted(set(env) & {name}) == []

    def _credential_fill(self, broker: push_broker.Broker, cwd: Path, host: str) -> subprocess.CompletedProcess[str]:
        """Ask git for the credential of *host* with the exact ``-c`` arguments of a broker remote command."""
        argv, env = broker._git_invocation(["ls-remote", "origin"], remote=True)
        for ambient_prompt in ("GIT_ASKPASS", "SSH_ASKPASS"):
            env.pop(ambient_prompt, None)
        return subprocess.run(
            [*argv[:5], "credential", "fill"],
            input=f"protocol=https\nhost={host}\n\n",
            capture_output=True,
            text=True,
            env=env,
            cwd=cwd,
            check=False,
        )

    def test_the_credential_helper_resolves_the_token_through_real_git(
        self, broker: push_broker.Broker, tmp_path: Path
    ) -> None:
        """The helper string genuinely reads ``GH_TOKEN``: git's own ``credential fill`` answers it, as in a push."""
        argv, _ = broker._git_invocation(["ls-remote", "origin"], remote=True)

        # git, then two -c flags: an empty credential.helper resets any ambient helper, then the token helper.
        assert argv[:5][0] == "git"
        assert argv[1:3] == ["-c", "credential.helper="]
        assert argv[3] == "-c"
        assert argv[4].startswith("credential.https://github.com.helper=")
        result = self._credential_fill(broker, tmp_path, "github.com")

        assert result.returncode == 0, result.stderr
        assert f"password={TOKEN}" in result.stdout
        assert "username=x-access-token" in result.stdout

    def test_the_credential_helper_answers_for_github_and_for_no_other_host(
        self, broker: push_broker.Broker, tmp_path: Path
    ) -> None:
        result = self._credential_fill(broker, tmp_path, "example.invalid")

        assert result.returncode != 0, "git found a credential for a host other than GitHub"
        assert TOKEN not in result.stdout + result.stderr

    def test_staging_is_held_by_a_thread_lock_and_a_file_lock_while_a_request_works_in_it(
        self, broker: push_broker.Broker
    ) -> None:
        lock_file = push_broker.staging_root(broker.state_home, broker.workspace_root) / "org__repo-a.lock"

        with broker._staging(REPO):
            assert broker._repository_lock(REPO).locked()
            with lock_file.open("w") as probe, pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)

        assert not broker._repository_lock(REPO).locked()

    def test_a_failing_remote_command_surfaces_git_s_reason_without_the_token(self, broker: push_broker.Broker) -> None:
        stderr = f"fatal: Authentication failed for 'https://x-access-token:{TOKEN}@github.com/x/y.git/'"
        with patch("devbench.push_broker.run_command", return_value=(128, "", stderr)):
            with pytest.raises(RuntimeError, match="Authentication failed") as raised:
                broker._run_git(["ls-remote", "origin"], cwd=Path("/"), remote=True)

        assert TOKEN not in str(raised.value)

    def test_the_debug_log_of_a_remote_command_never_carries_the_token(
        self, broker: push_broker.Broker, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="devbench.push_broker")
        with patch("devbench.push_broker.run_command", return_value=(0, "ok", "")):
            broker._run_git(["ls-remote", "origin"], cwd=Path("/"), remote=True)

        assert TOKEN not in caplog.text

    def test_a_git_timeout_is_a_loud_runtime_error(self, broker: push_broker.Broker) -> None:
        with patch("devbench.push_broker.run_command", return_value=(127, "", "git ls-remote: timed out after 600s")):
            with pytest.raises(RuntimeError, match="timed out after 600s"):
                broker._run_git(["ls-remote", "origin"], cwd=Path("/"), remote=True)

    def test_every_git_command_is_bounded_by_the_broker_request_timeout(self, broker: push_broker.Broker) -> None:
        with patch("devbench.push_broker.run_command", return_value=(0, "", "")) as run:
            broker._run_git(["fetch"], cwd=Path("/"), remote=True)

        assert run.call_args.kwargs["timeout"] == BROKER_REQUEST_TIMEOUT_SECONDS

    def test_the_git_commands_of_one_request_share_the_request_timeout(
        self, broker: push_broker.Broker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A request's commands draw on one budget, so the client's deadline is never outlived by the broker."""
        clock = iter([1000.0, 1000.0 + 250, 1000.0 + 500])
        monkeypatch.setattr(push_broker, "time", SimpleNamespace(monotonic=lambda: next(clock)))

        def two_commands(_op: str, _fields: dict[str, object]) -> None:
            broker._run_git(["fetch"], cwd=Path("/"))
            broker._run_git(["fetch"], cwd=Path("/"))

        monkeypatch.setitem(broker._handlers, "fetch", two_commands)
        with patch("devbench.push_broker.run_command", return_value=(0, "", "")) as run:
            broker.execute("fetch", {"repo": REPO, "ref": "main"})

        timeouts = [call.kwargs["timeout"] for call in run.call_args_list]
        assert timeouts == [BROKER_REQUEST_TIMEOUT_SECONDS - 250, BROKER_REQUEST_TIMEOUT_SECONDS - 500]

    def test_a_request_that_has_spent_its_timeout_fails_before_the_next_git_command(
        self, broker: push_broker.Broker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = iter([1000.0, 1000.0 + BROKER_REQUEST_TIMEOUT_SECONDS])
        monkeypatch.setattr(push_broker, "time", SimpleNamespace(monotonic=lambda: next(clock)))
        monkeypatch.setitem(broker._handlers, "fetch", lambda _op, _fields: broker._run_git(["fetch"], cwd=Path("/")))

        with patch("devbench.push_broker.run_command") as run:
            with pytest.raises(RuntimeError, match=f"exceeded its {BROKER_REQUEST_TIMEOUT_SECONDS}s timeout"):
                broker.execute("fetch", {"repo": REPO, "ref": "main"})

        run.assert_not_called()

    def test_the_request_timeout_does_not_outlive_its_request(
        self, broker: push_broker.Broker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(broker._handlers, "fetch", lambda _op, _fields: None)
        broker.execute("fetch", {"repo": REPO, "ref": "main"})

        with patch("devbench.push_broker.run_command", return_value=(0, "", "")) as run:
            broker._run_git(["fetch"], cwd=Path("/"))

        assert run.call_args.kwargs["timeout"] == BROKER_REQUEST_TIMEOUT_SECONDS


# ---------------------------------------------------------------------------
# Remaining behavior of the server, the credential helpers and the remote URL
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestServerEdges:
    @pytest.mark.parametrize("method", ["GET", "PUT", "DELETE", "PATCH"])
    def test_every_method_but_post_is_refused_with_400(self, server: push_broker.BrokerServer, method: str) -> None:
        status, raw = raw_request(server, method, "push", key=server.key)

        assert status == 400
        assert "use POST" in json.loads(raw)["error"]["message"]

    @pytest.mark.parametrize(
        "raw",
        [
            pytest.param(b"[" * 100_000, id="array-nested-past-the-recursion-limit"),
            pytest.param(b"1" * 6000, id="integer-of-6000-digits"),
        ],
    )
    def test_a_body_json_cannot_decode_is_refused_with_400_and_the_server_keeps_serving(
        self,
        server: push_broker.BrokerServer,
        caplog: pytest.LogCaptureFixture,
        capfd: pytest.CaptureFixture[str],
        raw: bytes,
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="devbench.push_broker"):
            status, answer = raw_request(server, "POST", "push", key=server.key, body=raw)
            after, _ = post(server, "no-such-operation", {}, key=server.key)

        assert status == 400
        assert "not valid JSON" in json.loads(answer)["error"]["message"]
        assert "[BROKER_REFUSED] push: the request body is not valid JSON" in caplog.text
        assert "Traceback" not in capfd.readouterr().err
        assert after == 400, "the server must answer the next request"

    @pytest.mark.parametrize("stall", ["connects-and-sends-nothing", "stops-inside-the-headers", "declares-a-body"])
    def test_a_client_that_stops_sending_is_dropped_wherever_it_stops_and_only_a_stalled_body_is_logged(
        self,
        broker: push_broker.Broker,
        verified_scanner: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        stall: str,
    ) -> None:
        monkeypatch.setattr(push_broker, "BROKER_HANDLER_READ_TIMEOUT_SECONDS", 1.0)
        with (
            caplog.at_level(logging.WARNING, logger="devbench.push_broker"),
            push_broker.BrokerServer(broker) as running,
        ):
            request_line = f"POST /push HTTP/1.0\r\n{BROKER_KEY_HEADER}: {running.key}\r\n"
            sent = {
                "connects-and-sends-nothing": "",
                "stops-inside-the-headers": f"{request_line}Content-Le",
                "declares-a-body": f"{request_line}Content-Length: 10\r\n\r\n",
            }[stall].encode()
            client = socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM)
            client.settimeout(LISTENER_JOIN_TIMEOUT_SECONDS)
            client.connect(str(running.socket))
            client.sendall(sent)
            answered = client.recv(65536)
            client.close()

        assert answered == b"", "the broker closes the connection without an answer"
        assert ("[BROKER_REFUSED] push: the request was not received in time" in caplog.text) == (
            stall == "declares-a-body"
        )
        assert "Traceback" not in caplog.text

    def test_the_status_codes_are_http_status_members_not_integer_constants(self) -> None:
        assert not [name for name in vars(push_broker) if name.startswith("HTTP_")]

    def test_a_content_length_that_is_not_a_number_is_refused(self, server: push_broker.BrokerServer) -> None:
        status, raw = raw_request(server, "POST", "push", key=server.key, headers={"Content-Length": "many"})

        assert status == 400
        assert "Content-Length is not a non-negative integer" in raw

    def test_an_unexpected_failure_answers_500_with_a_generic_message_and_logs_it(
        self,
        server: push_broker.BrokerServer,
        broker: push_broker.Broker,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        def explode(_op: str, _request: object) -> object:
            raise ZeroDivisionError(f"internal detail {TOKEN}")

        monkeypatch.setattr(broker, "execute", explode)

        with caplog.at_level(logging.ERROR, logger="devbench.push_broker"):
            status, raw = post(server, "gh", GH_FIND, key=server.key)

        assert status == 500
        answer = json.loads(raw)
        assert answer["error"]["kind"] == "internal"
        assert "ZeroDivisionError" not in raw
        assert "internal detail" not in raw
        assert TOKEN not in raw
        assert "broker operation failed unexpectedly: ZeroDivisionError" in caplog.text

    def test_a_result_that_holds_the_token_is_redacted_before_it_is_written_to_the_socket(
        self, server: push_broker.BrokerServer, broker: push_broker.Broker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def leak(_op: str, _request: object) -> dict[str, object]:
            return {"returncode": 0, "stdout": f"token {TOKEN} was echoed", "stderr": ""}

        monkeypatch.setattr(broker, "execute", leak)

        status, raw = post(server, "gh", GH_FIND, key=server.key)

        assert status == 200
        assert TOKEN not in raw
        assert json.loads(raw)["result"]["stdout"] == f"token {BROKER_REDACTION_MARKER} was echoed"

    FAILURE_STATUSES = pytest.mark.parametrize(
        ("failure", "status"),
        [
            pytest.param(secret_scan.SecretFindings((), secret_scan.SOURCE_PR_TEXT), 422, id="findings"),
            pytest.param(secret_scan.SecretScanUnavailable("no gitleaks"), 422, id="scanner-unavailable"),
            pytest.param(secret_scan.SecretScanError("count mismatch"), 422, id="scan-error"),
            pytest.param(subprocess.TimeoutExpired("gh", 5), 504, id="timeout"),
            pytest.param(RuntimeError("git failed"), 500, id="runtime"),
            pytest.param(ZeroDivisionError("x"), 500, id="unexpected"),
        ],
    )

    @FAILURE_STATUSES
    def test_encode_failure_returns_the_http_status_of_each_failure(
        self, broker: push_broker.Broker, failure: Exception, status: int
    ) -> None:
        answered, _ = push_broker.encode_failure(broker, failure)

        assert answered == status

    @FAILURE_STATUSES
    def test_each_failure_is_answered_over_the_socket_with_its_http_status(
        self,
        server: push_broker.BrokerServer,
        broker: push_broker.Broker,
        monkeypatch: pytest.MonkeyPatch,
        failure: Exception,
        status: int,
    ) -> None:
        def fail(_op: str, _request: object) -> object:
            raise failure

        monkeypatch.setattr(broker, "execute", fail)

        answered, _ = post(server, "gh", GH_FIND, key=server.key)

        assert answered == status

    def test_the_client_turns_an_unclassified_error_into_a_runtime_error(self) -> None:
        error = push_broker.decode_failure("gh", 500, {"kind": "internal", "message": "the broker failed"})

        assert isinstance(error, RuntimeError)
        assert str(error) == "the broker failed"


@pytest.mark.unit
class TestTagChainWalk:
    """``_scan_tag_messages`` follows a tag's ``object`` line, so that line must be an object id and never an option."""

    @pytest.mark.parametrize(
        "header",
        [
            pytest.param("object --upload-pack=x\ntype commit", id="an-option-for-an-object-id"),
            pytest.param("type commit\ntag odd", id="no-object-line"),
            pytest.param("", id="empty-header"),
        ],
    )
    def test_a_tag_object_that_names_no_object_id_is_refused_before_anything_is_run_on_it(
        self, broker: push_broker.Broker, verified_scanner: MagicMock, monkeypatch: pytest.MonkeyPatch, header: str
    ) -> None:
        commands: list[list[str]] = []
        answers = iter(["tag\n", f"{header}\n\nmessage\n"])

        def run_git(args: list[str], *, cwd: Path, remote: bool = False) -> str:
            commands.append(args)
            return next(answers)

        monkeypatch.setattr(broker, "_run_git", run_git)
        monkeypatch.setattr(secret_scan, "scan_text", MagicMock(return_value=()))

        with pytest.raises(secret_scan.SecretScanError, match="names no target"):
            broker._scan_tag_messages(Path("/staging"), SHA)

        assert commands == [["cat-file", "-t", SHA], ["cat-file", "tag", SHA]]

    def test_a_tag_message_that_is_not_valid_utf_8_is_refused_as_a_scan_error(
        self, broker: push_broker.Broker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        answers = iter(["tag\n"])

        def run_git(args: list[str], *, cwd: Path, remote: bool = False) -> str:
            try:
                return next(answers)
            except StopIteration:
                raise UnicodeDecodeError("utf-8", b"\xe9", 0, 1, "invalid continuation byte") from None

        monkeypatch.setattr(broker, "_run_git", run_git)

        with pytest.raises(secret_scan.SecretScanError, match="a tag message is not valid UTF-8"):
            broker._scan_tag_messages(Path("/staging"), SHA)


@pytest.mark.unit
class TestTokenHandling:
    def test_a_scanner_that_is_no_longer_the_verified_one_is_refused_before_text_is_scanned(
        self, broker: push_broker.Broker, verified_scanner: MagicMock, fake_gh: SimpleNamespace
    ) -> None:
        broker.verify_scanner()
        verified_scanner.return_value = Path("/swapped/gitleaks")

        with pytest.raises(secret_scan.SecretScanUnavailable, match="verified at start"):
            broker.gh("create_pr", {"repo": REPO, "branch": "x", "title": "T", "body": "B"})

        assert not fake_gh.ran()


@pytest.mark.unit
class TestRemoteUrl:
    def test_the_url_is_built_from_the_canonical_repo_name(self) -> None:
        assert push_broker.github_remote_url("org/repo-a") == "https://github.com/org/repo-a.git"

    def test_a_broker_built_without_a_remote_url_pushes_to_github(self, tmp_path: Path) -> None:
        broker = push_broker.Broker(repos={REPO: tmp_path}, token=TOKEN, state_home=tmp_path, workspace_root=tmp_path)

        assert broker._remote_url(REPO) == "https://github.com/org/repo-a.git"


def bound_listener(path: str) -> socket_module.socket:
    """Bind and listen on the Unix socket *path*: what a server factory hands back."""
    listener = socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM)
    try:
        listener.bind(path)
        listener.listen(1)
    except OSError:
        listener.close()
        raise
    return listener


@contextlib.contextmanager
def umask_of(value: int) -> Iterator[None]:
    """Run with the process umask set to *value*, and restore it."""
    previous = os.umask(value)
    try:
        yield
    finally:
        os.umask(previous)


@pytest.mark.unit
class TestDockerSocketPath:
    """The Docker proxy socket sits in the broker's run directory and follows the broker's session naming."""

    def test_the_unnamed_session_uses_docker_sock_next_to_broker_sock(self, tmp_path: Path) -> None:
        home, workspace = isolated_state_home(), tmp_path / "workspace"

        docker = push_broker.docker_socket_path(home, workspace)

        assert docker == push_broker.socket_path(home, workspace).parent / BROKER_DOCKER_SOCKET_FILE_NAME
        assert docker == push_broker.docker_socket_path(home, workspace, SESSION_DEFAULT_NAME)

    def test_a_named_session_gets_a_hashed_name_with_the_length_of_the_brokers(self, tmp_path: Path) -> None:
        home, workspace = isolated_state_home(), tmp_path / "workspace"

        docker = push_broker.docker_socket_path(home, workspace, "second")
        broker = push_broker.socket_path(home, workspace, "second")

        digest = hashlib.sha256(b"second").hexdigest()[:BROKER_SESSION_HASH_LENGTH]
        assert docker.name == BROKER_DOCKER_NAMED_SOCKET_FILE_TEMPLATE.format(hash=digest)
        assert docker.parent == broker.parent
        assert docker.stem.removeprefix("docker-") == broker.stem.removeprefix("broker-")
        assert len(digest) == BROKER_SESSION_HASH_LENGTH

    def test_sessions_and_the_two_sockets_never_share_a_path(self, tmp_path: Path) -> None:
        home, workspace = isolated_state_home(), tmp_path / "workspace"
        paths = {
            push_broker.docker_socket_path(home, workspace),
            push_broker.docker_socket_path(home, workspace, "second"),
            push_broker.docker_socket_path(home, workspace, "third"),
            push_broker.socket_path(home, workspace),
            push_broker.socket_path(home, workspace, "second"),
        }

        assert len(paths) == 5


@pytest.mark.unit
class TestSharedSocketHelpers:
    """The directory, stale-socket and bind steps that the broker and the Docker proxy both take."""

    def socket_file(self, name: str = "unit.sock") -> Path:
        return isolated_state_home() / "helpers" / name

    def test_a_missing_run_directory_is_created_with_the_run_directory_mode_the_umask_may_only_narrow(self) -> None:
        target = self.socket_file()

        with umask_of(0o000):
            push_broker.prepare_socket_directory(target, "unit")

        assert stat.S_IMODE(target.parent.stat().st_mode) == BROKER_RUN_DIR_MODE

    def test_a_directory_that_exists_is_left_exactly_as_it_was_found(self) -> None:
        target = self.socket_file()
        target.parent.mkdir(parents=True)
        target.parent.chmod(0o750)

        push_broker.prepare_socket_directory(target, "unit")

        assert stat.S_IMODE(target.parent.stat().st_mode) == 0o750

    def test_a_stale_socket_file_is_cleared(self) -> None:
        target = self.socket_file()
        target.parent.mkdir(parents=True)
        bound_listener(str(target)).close()
        assert target.exists()

        push_broker.prepare_socket_directory(target, "unit")

        assert not target.exists()

    def test_a_socket_that_is_serving_is_refused_and_left_alone(self) -> None:
        target = self.socket_file()
        target.parent.mkdir(parents=True)
        listener = bound_listener(str(target))
        try:
            with pytest.raises(RuntimeError, match=f"another unit is already serving {target}"):
                push_broker.prepare_socket_directory(target, "unit")
        finally:
            listener.close()

        assert target.exists()

    def test_a_stale_entry_that_cannot_be_cleared_names_the_directory(self) -> None:
        target = self.socket_file()
        target.mkdir(parents=True)

        with pytest.raises(RuntimeError, match=f"cannot prepare the unit run directory {target.parent}: "):
            push_broker.prepare_socket_directory(target, "unit")

    def test_a_directory_below_a_regular_file_names_the_directory(self) -> None:
        blocker = isolated_state_home() / "blocker"
        blocker.parent.mkdir(parents=True, exist_ok=True)
        blocker.write_text("x", encoding="utf-8")
        target = blocker / "run" / "unit.sock"

        with pytest.raises(RuntimeError, match=f"cannot prepare the unit run directory {target.parent}: "):
            push_broker.prepare_socket_directory(target, "unit")

    def test_serving_is_true_only_for_a_socket_that_accepts_connections(self) -> None:
        target = self.socket_file()
        target.parent.mkdir(parents=True)
        assert not push_broker.socket_is_serving(target)
        listener = bound_listener(str(target))
        try:
            assert push_broker.socket_is_serving(target)
        finally:
            listener.close()
        assert target.exists()
        assert not push_broker.socket_is_serving(target)

    def test_the_bind_runs_the_factory_with_the_path_under_the_bind_umask_and_leaves_the_socket_owner_only(
        self,
    ) -> None:
        target = self.socket_file()
        target.parent.mkdir(parents=True)
        seen: list[tuple[str, int]] = []

        def factory(path: str) -> socket_module.socket:
            current = os.umask(0)
            os.umask(current)
            seen.append((path, current))
            return bound_listener(path)

        with umask_of(0o022):
            listener = push_broker.bind_owner_only(target, "unit", factory)
            restored = os.umask(0o022)
        try:
            assert seen == [(str(target), 0o177)]
            assert restored == 0o022
            assert stat.S_IMODE(target.stat().st_mode) == BROKER_SOCKET_MODE
        finally:
            listener.close()

    def test_an_error_without_an_errno_names_the_path_length_and_the_state_home(self) -> None:
        target = self.socket_file()

        def factory(path: str) -> socket_module.socket:
            raise OSError("AF_UNIX path too long")

        with umask_of(0o022):
            with pytest.raises(RuntimeError) as raised:
                push_broker.bind_owner_only(target, "unit", factory)
            restored = os.umask(0o022)

        assert restored == 0o022
        text = str(raised.value)
        assert text.startswith(f"cannot bind the unit socket {target}: AF_UNIX path too long. ")
        assert "limited to about 100 bytes; set XDG_STATE_HOME to a shorter directory." in text
        assert "writable" not in text

    def test_an_error_with_an_errno_names_a_writable_local_directory(self) -> None:
        target = self.socket_file()

        def factory(path: str) -> socket_module.socket:
            raise PermissionError(errno.EACCES, "Permission denied")

        with pytest.raises(RuntimeError) as raised:
            push_broker.bind_owner_only(target, "unit", factory)

        text = str(raised.value)
        assert text.startswith(f"cannot bind the unit socket {target}: ")
        assert "Permission denied" in text
        assert "Set XDG_STATE_HOME to a writable directory on a local filesystem." in text
        assert "shorter" not in text


@pytest.mark.unit
class TestTheBrokerUsesTheSharedHelpers:
    """The broker's own start goes through the helpers by name, so the proxy and the broker cannot drift apart."""

    def test_start_prepares_the_directory_and_binds_through_the_helpers_with_the_name_broker(
        self, broker: push_broker.Broker, verified_scanner: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[tuple[str, Path, str]] = []
        real_prepare, real_bind = push_broker.prepare_socket_directory, push_broker.bind_owner_only

        def prepare(socket_file: Path, what: str) -> None:
            calls.append(("prepare", socket_file, what))
            real_prepare(socket_file, what)

        def bind(socket_file: Path, what: str, make_server: Callable[[str], Any]) -> Any:
            calls.append(("bind", socket_file, what))
            return real_bind(socket_file, what, make_server)

        monkeypatch.setattr(push_broker, "prepare_socket_directory", prepare)
        monkeypatch.setattr(push_broker, "bind_owner_only", bind)

        with push_broker.BrokerServer(broker) as running:
            expected = [("prepare", running.socket, "broker"), ("bind", running.socket, "broker")]

        assert calls == expected

    def test_a_socket_the_helper_finds_serving_refuses_the_start(
        self, broker: push_broker.Broker, verified_scanner: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        running = push_broker.BrokerServer(broker)
        running.socket.parent.mkdir(parents=True)
        bound_listener(str(running.socket)).close()
        monkeypatch.setattr(push_broker, "socket_is_serving", lambda socket_file: True)

        with pytest.raises(RuntimeError, match=f"another broker is already serving {running.socket}"):
            running.start()
