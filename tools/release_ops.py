#!/usr/bin/env python3
"""release_ops: the merge gate (``merge``, spec 1 section 4.3) and the release publisher (``publish``, section 4.4).

``merge``: the merge-to-main workflow runs it with a short-lived GitHub App token. It refuses unless
the pull request is open, not a draft, based on main, titled as a conventional commit, green on
every check the main ruleset requires plus one ``Tests (Python X.Y)`` per version its head
declares, and mergeable. It then squash-merges with the head commit pinned, sets the squash
subject to ``<PR title> (#<n>)`` and a fixed body, and reads the commit back to confirm the
subject. The ``main-merge-gate`` ruleset that leaves the release App as the only actor able to
update main is applied by the operator after the workflow merges; docs/releasing.md describes
it. Until then a person can still merge by hand.

``publish``: the release workflow runs it after python-semantic-release (PSR) has committed
``chore(release): X.Y.Z`` and tagged ``X.Y.Z`` locally. It guards that commit, pushes the branch and
the tag in one ``git push --atomic`` and makes sure the GitHub release exists. Run in a git
checkout; it runs git and nothing else.

Usage:
    python3 tools/release_ops.py merge --repo OWNER/NAME --pr N [--base BRANCH] [--run-url URL]
                                       [--dry-run] [--pyproject PATH]
    python3 tools/release_ops.py publish --repo OWNER/NAME --before SHA [--branch BRANCH]
                                         [--remote NAME] [--dry-run] [--pyproject PATH]

Environment:
    GH_TOKEN             required; the token every request carries
    GITHUB_API_URL       optional; an https URL, default https://api.github.com
    GITHUB_SERVER_URL    optional (publish); the release link in the summary, default https://github.com
    GITHUB_ACTIONS       optional; ``true`` turns messages into workflow annotations
    GITHUB_STEP_SUMMARY  optional; a file the job summary is appended to

``merge`` runs these steps in order (each passed check prints ``ok <check>``):

 1. read the pull request (404: E-GATE-01)
 2. open and not merged (E-GATE-02), not a draft (E-GATE-03), based on --base (E-GATE-04)
 3. the title, and ``<title> (#<n>)``, are valid conventional commits under the rules of the
    checked-out pyproject.toml (E-GATE-05; a rules failure prints its config error, exit 3)
 4. the ruleset names at least one required check (E-GATE-07); the head's pyproject.toml gives
    the supported Python versions, each of which adds ``Tests (Python X.Y)`` (E-GATE-15, and
    W-GATE-01 for each one the ruleset lacks)
 5. every required check is green on the head commit (E-GATE-06)
 6. GitHub has computed mergeability (E-GATE-09) and there are no conflicts (E-GATE-08)
 7. with --dry-run: print the planned commit and stop
 8. squash-merge (E-GATE-11 for HTTP 409, E-GATE-10 for 405 and 422, E-GATE-14 otherwise)
 9. the merged commit's subject equals the planned one (E-GATE-12)
10. print the result

``publish`` runs these steps in order:

 1. --before is HEAD or an ancestor of it (E-PUB-10)
 2. W-PUB-01 for every commit after the newest version tag reachable from --before whose subject is
    not a conventional commit; the exit code is unaffected
 3. HEAD is --before: nothing was created (I-PUB-02); go to step 6
 4. guard the release commit: exactly one commit on top of --before (E-PUB-01), its subject is
    ``chore(release): X.Y.Z`` (E-PUB-02), tag X.Y.Z points at it (E-PUB-03), it changes only the
    content of tracked files, no mode, type or submodule entry (E-PUB-04), and uv.lock, if changed,
    differs in exactly one line, the project's version (E-PUB-05)
 5. ``git push --atomic <remote> HEAD:refs/heads/<branch> refs/tags/X.Y.Z`` (E-PUB-06); skipped by
    --dry-run
 6. ensure the GitHub release of the newest version tag merged into HEAD: nothing to do when its
    commit is not a release commit (I-PUB-05) or the release exists (I-PUB-04), else create it with
    generated notes (I-PUB-03; E-PUB-07 for any other answer); --dry-run only says it would
 7. append the summary

The tracked files are the ``version_toml`` and ``version_variables`` files, the changelog file,
all read from ``[tool.semantic_release]`` in --pyproject, and uv.lock (E-PUB-09 when a key is
missing or malformed).

Exit codes:
    0  merged, a dry run that would merge, or published (including nothing to do)
    1  refused before any write
    2  usage error (argparse)
    3  configuration or environment error: no GH_TOKEN, a bad GITHUB_API_URL, a rules failure, a
       missing tracked-file key, git that cannot run, or a job summary that cannot be written
       after a run that would otherwise exit 0
    4  GitHub rejected the merge or a call failed; for ``publish`` also a failed push
    5  ``merge`` only: merged, but the commit subject differs: an alarm, the commit is already on main

Every E- message goes to stderr, and under GitHub Actions also to stdout as ``::error::<id>
<message>``; ``%``, CR and LF are escaped as GitHub requires. W- messages are annotated as
``::warning::``, and I- messages go to stdout. The token is never printed: every line the tool
writes has it, and the base64 form git sends it in, replaced with ``***``.

Importable API: ``main``, ``GitHubClient`` and the ``Transport`` it sends through. A test passes a
fake transport and a recording ``sleep`` to ``main``, so the tool runs with no network and no waiting;
``publish`` runs real git in the current directory. The only wait in this module is the bounded
mergeability poll.
"""

from __future__ import annotations

import argparse
import base64
import copy
import functools
import http.client
import json
import os
import posixpath
import re
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple, Protocol
from urllib.parse import quote, urlencode, urlsplit

from conventional_title import INVALID_PREFIX as TITLE_REASON_PREFIX
from conventional_title import ConfigError, TitleRules, escape_annotation, load_rules, validate
from python_versions import PythonVersionsError, parse_python_versions

PROG = "release_ops.py"
DEFAULT_API_URL = "https://api.github.com"
DEFAULT_SERVER_URL = "https://github.com"
DEFAULT_BASE = "main"
DEFAULT_REMOTE = "origin"
DEFAULT_PYPROJECT = Path("pyproject.toml")
HEAD_PYPROJECT = "pyproject.toml"
MERGE_METHOD = "squash"
COMMIT_BODY = "Merged by the merge-to-main workflow"

# The GitHub Actions app: Section 5.4 pins every required context to it, so the Python test checks
# this gate adds are pinned to it too.
ACTIONS_APP_ID = 15368
TESTS_CONTEXT = "Tests (Python {version})"
RULE_STATUS_CHECKS = "required_status_checks"

MERGEABLE_POLL_ATTEMPTS = 5
MERGEABLE_POLL_DELAY_SECONDS = 3

# Mirrors devbench's _GOOD_CHECK_CONCLUSIONS (src/devbench/github/git_ops.py). The gate runs under the
# runner's system python3 without the project installed, so it cannot import devbench.
GOOD_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
STATE_MISSING = "missing"
STATUS_COMPLETED = "completed"

PAGE_SIZE = 100
REQUEST_TIMEOUT_SECONDS = 30
GIT_TIMEOUT_SECONDS = 300
API_VERSION = "2022-11-28"
SHA_DISPLAY_LENGTH = 7
MASK = "***"
# The user name actions/checkout pairs with the token in the credential header it configures for git.
CHECKOUT_USER = "x-access-token"
NO_MESSAGE = "no message in the response"

HTTP_OK = 200
HTTP_CREATED = 201
HTTP_NOT_FOUND = 404
HTTP_CONFLICT = 409
HTTP_UNPROCESSABLE = 422
HTTP_REJECTED = frozenset({405, HTTP_UNPROCESSABLE})
HTTP_NO_STATUS = 0

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_CONFIG = 3
EXIT_GITHUB = 4
EXIT_POST_MERGE = 5

TOKEN_VARIABLE = "GH_TOKEN"
API_URL_VARIABLE = "GITHUB_API_URL"
SERVER_URL_VARIABLE = "GITHUB_SERVER_URL"
ACTIONS_VARIABLE = "GITHUB_ACTIONS"
SUMMARY_VARIABLE = "GITHUB_STEP_SUMMARY"

# python_versions.PythonVersionsError text starts with this label. The gate drops it, and the label of
# the title tool, from the reasons it embeds, so a line does not carry a label twice.
PYTHON_VERSIONS_ERROR_PREFIX = "error: "

COMMIT_ID = re.compile(r"[0-9a-f]{40}")
COMMIT_ID_PREFIX = re.compile(r"[0-9a-f]{7,40}")
REMOTE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]*")
PULL_NUMBER = re.compile(r"[1-9][0-9]*")
REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*/(?!\.{1,2}\Z)[A-Za-z0-9_.-]+")
NO_WHITESPACE_OR_CONTROL = r"[^\s\x00-\x1f\x7f-\x9f]+"
BRANCH = re.compile(NO_WHITESPACE_OR_CONTROL)
RUN_URL = re.compile(f"https://{NO_WHITESPACE_OR_CONTROL}")
# Characters that Markdown or a table would read as markup in a summary cell.
MARKDOWN_SPECIAL = re.compile(r"([\\`*_\[\]<>|~])")
LINE_BREAKS = re.compile(r"\s*[\r\n]+\s*")

# publish (spec 1 section 4.4). The release commit PSR makes, the tags it reads, and the files it may touch.
# ASCII digits only: ``\d`` would also match the digits of other scripts.
VERSION_TAG = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
RELEASE_SUBJECT = "chore(release): {version}"
RELEASE_SUBJECT_PATTERN = re.compile(r"chore\(release\): ([0-9]+\.[0-9]+\.[0-9]+)")
LOCK_FILE = "uv.lock"
RELEASE_TABLE = "[tool.semantic_release]"
PROJECT_TABLE = "[project]"
CHANGELOG_KEY = "changelog.default_templates.changelog_file"
# The git modes a tracked file may have: a regular file, and an executable one. A symlink is 120000, a gitlink 160000.
REGULAR_MODES = frozenset({"100644", "100755"})
MODE_CHANGE = "{name} (mode {old} to {new})"
ALREADY_EXISTS = "already_exists"
NO_TAG_TEXT = "the start of the history"
NONE_TEXT = "none"

# ---------------------------------------------------------------------------
# The message catalog (spec 1 section 7.2)
# ---------------------------------------------------------------------------


class Entry(NamedTuple):
    """One catalog message: its id (None for a message that has none) and its template."""

    gate_id: str | None
    template: str


NOT_FOUND = Entry("E-GATE-01", "PR #{number} not found in {repo}")
NOT_OPEN = Entry("E-GATE-02", "PR #{number} is {state}; only open PRs can be merged")
IS_DRAFT = Entry("E-GATE-03", "PR #{number} is a draft; mark it ready for review first")
WRONG_BASE = Entry("E-GATE-04", "PR #{number} targets {actual}; this gate merges only into {base}")
BAD_TITLE = Entry("E-GATE-05", "PR #{number} title is not a conventional commit: {reason}")
CHECKS_NOT_GREEN = Entry("E-GATE-06", "required checks are not green on {sha7}: {failures}")
NO_REQUIRED_CHECKS = Entry(
    "E-GATE-07",
    "the {base} ruleset requires no status checks; refusing to merge (configuration drift, see docs/releasing.md)",
)
CONFLICTS = Entry("E-GATE-08", "PR #{number} has merge conflicts with {base}")
MERGEABLE_UNKNOWN = Entry(
    "E-GATE-09", "GitHub has not computed mergeability for PR #{number} after {attempts} attempts; dispatch again"
)
MERGE_REJECTED = Entry("E-GATE-10", "merge rejected by GitHub (HTTP {status}): {message}")
HEAD_CHANGED = Entry(
    "E-GATE-11", "head of PR #{number} changed after checks were verified; dispatch again after CI finishes"
)
SUBJECT_MISMATCH = Entry("E-GATE-12", 'merged commit {sha7} has subject "{actual}", expected "{expected}"')
NO_TOKEN = Entry("E-GATE-13", "GH_TOKEN is not set")
API_ERROR = Entry("E-GATE-14", "GitHub API error (HTTP {status}) on {method} {path}: {message}")
NO_PYTHON_CHECKS = Entry("E-GATE-15", "cannot derive the Python test checks from pyproject.toml at {sha7}: {reason}")
DECLARED_NOT_REQUIRED = Entry(
    "W-GATE-01",
    'required check "{context}" is declared in pyproject.toml but missing from the {base} ruleset; '
    "the gate requires it anyway; add it (docs/releasing.md)",
)
# The ``publish`` messages (spec 1 section 7.2). I- messages go to stdout, W- messages are warnings.
NOT_ONE_COMMIT = Entry("E-PUB-01", "expected exactly one release commit on top of {before7}, found {count}")
BAD_RELEASE_SUBJECT = Entry("E-PUB-02", 'release commit subject "{subject}" is not "chore(release): <X.Y.Z>"')
TAG_NOT_ON_HEAD = Entry("E-PUB-03", "tag {tag} does not point at the release commit {head7}")
UNTRACKED_FILES = Entry("E-PUB-04", "release commit touches files outside the tracked set: {files}")
LOCK_CHANGED = Entry(
    "E-PUB-05",
    "uv.lock changes more than the {package} version line; refresh uv.lock on main through a PR first",
)
PUSH_FAILED = Entry("E-PUB-06", "atomic push of {branch} and tag {tag} failed; neither ref changed: {stderr}")
PUBLISH_API_ERROR = Entry("E-PUB-07", "GitHub API error (HTTP {status}) on {method} {path}: {message}")
PUBLISH_NO_TOKEN = Entry("E-PUB-08", "GH_TOKEN is not set")
CONFIG_KEY_MISSING = Entry("E-PUB-09", "config error: {table} is missing {key}")
CONFIG_KEY_INVALID = Entry("E-PUB-09", "config error: {table} {key} must be {expected}")
PUBLISH_RULES_ERROR = Entry("E-PUB-09", "{message}")
NOT_ANCESTOR = Entry("E-PUB-10", "--before {before} is not HEAD or an ancestor of HEAD")
NOT_CONVENTIONAL = Entry(
    "W-PUB-01",
    'commit {sha7} on {branch} since {tag} is not a conventional commit: "{subject}"; '
    "it does not count toward any release",
)
RELEASED = Entry("I-PUB-01", "released {tag}: pushed {branch} and tag {tag} atomically")
NO_RELEASE = Entry("I-PUB-02", "No release: no releasable commits since {tag}")
RELEASE_CREATED = Entry("I-PUB-03", "created GitHub release {tag}")
RELEASE_EXISTS = Entry("I-PUB-04", "GitHub release {tag} exists")
PRE_PIPELINE = Entry("I-PUB-05", "newest tag {tag} predates the release pipeline; nothing to reconcile")
# Lines the catalog gives no id: what a dry run says in place of a write.
DRY_RUN_NOTHING_TO_PUSH = "dry run: nothing to push; the planned version is in the PSR step log"
DRY_RUN_WOULD_PUSH = "dry run: would push {branch} and tag {tag} atomically"
DRY_RUN_WOULD_CREATE = "dry run: would create GitHub release {tag}"
# Messages the catalog does not number: an E-TITLE-2x config error is printed as it is, a bad
# GITHUB_API_URL is a configuration error of this tool, and so is git that cannot run.
CONFIG_ERROR = Entry(None, "{message}")
BAD_API_URL = Entry(None, "config error: GITHUB_API_URL must be an https URL with a host, got {url}")
GIT_FAILED = Entry(None, "git {command} failed: {reason}")

# The `ok <check>` lines (spec 1 section 7.3), in the order the gate passes them.
CHECK_EXISTS = "pull request exists"
CHECK_OPEN = "pull request is open"
CHECK_READY = "pull request is ready for review"
CHECK_BASE = "pull request targets {base}"
CHECK_TITLE = "title is a conventional commit"
CHECK_RULESET = "ruleset requires status checks"
CHECK_PYTHON = "Python test checks derived from pyproject.toml"
CHECK_GREEN = "required checks are green"
CHECK_MERGEABLE = "pull request is mergeable"
CHECK_SUBJECT = "merged commit subject matches"

RESULT_DRY_RUN = "dry run: would merge"
RESULT_MERGED = "merged as {sha7}"
RESULT_REFUSED = "refused: {text}"

# The job summaries (spec 1 section 5.6) and the results of a publish run.
MERGE_HEADING = "### Merge to main"
RELEASE_HEADING = "### Release"
SUMMARY_ERROR = "error: cannot write {variable} {path}: {reason}"
RESULT_FIELD = "Result"
RESULT_RELEASED = "Released {tag}"
RESULT_CREATED = "Created missing GitHub release {tag}"
RESULT_PUBLISH_DRY_RUN = "dry run: nothing pushed; the planned version is in the PSR step log"
RECONCILE_ROW = "Newest tag {tag} predates the release pipeline; nothing to reconcile"
WOULD_CREATE_ROW = "would create {url}"
RELEASE_URL = "{server}/{repo}/releases/tag/{tag}"
WARNINGS_ROW = "{count} (W-PUB-01)"


class GateError(Exception):
    """A refusal or failure of ``merge`` or ``publish``; ``str(error)`` is its message, ``exit_code`` its exit code."""

    exit_code: int

    def __init__(self, entry: Entry, **fields: object) -> None:
        super().__init__(entry.template.format(**fields))
        self.gate_id = entry.gate_id

    @property
    def annotation_text(self) -> str:
        """``<id> <message>``, or the message alone for an error the catalog gives no id."""
        return f"{self.gate_id} {self}" if self.gate_id else str(self)


class RefusalError(GateError):
    """The tool refused before any write (exit 1)."""

    exit_code = EXIT_REFUSED


class GateConfigError(GateError):
    """A configuration or environment error (exit 3)."""

    exit_code = EXIT_CONFIG


class GitHubError(GateError):
    """GitHub rejected the merge, a call failed or answered in an unexpected shape, or the push failed (exit 4)."""

    exit_code = EXIT_GITHUB


class PostMergeError(GateError):
    """The merge happened but its result is not what was planned (exit 5)."""

    exit_code = EXIT_POST_MERGE


# ---------------------------------------------------------------------------
# GitHub: one transport, one client, one response type
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RawResponse:
    """What a transport returns: the HTTP status and the undecoded body."""

    status: int
    body: bytes


class Transport(Protocol):
    """What ``GitHubClient`` sends through; a test passes a fake that implements it."""

    def send(self, method: str, path: str, headers: Mapping[str, str], body: bytes | None) -> RawResponse:
        """Send one request and return the answer; raise OSError or http.client.HTTPException on a failure."""


class ApiEndpoint(NamedTuple):
    """The host, port and path prefix of ``GITHUB_API_URL``."""

    host: str
    port: int | None
    prefix: str


def parse_api_url(url: str) -> ApiEndpoint:
    """Split an https API URL, or raise GateConfigError: the token is sent to this host, so it must be https."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise GateConfigError(BAD_API_URL, url=json.dumps(url)) from exc
    if parts.scheme != "https" or not parts.hostname:
        raise GateConfigError(BAD_API_URL, url=json.dumps(url))
    return ApiEndpoint(parts.hostname, port, parts.path.rstrip("/"))


class HttpsTransport:
    """The real transport: one ``http.client.HTTPSConnection`` per request, closed afterwards."""

    def __init__(self, endpoint: ApiEndpoint, timeout_seconds: float = REQUEST_TIMEOUT_SECONDS) -> None:
        self._endpoint = endpoint
        self._timeout_seconds = timeout_seconds

    def send(self, method: str, path: str, headers: Mapping[str, str], body: bytes | None) -> RawResponse:
        connection = http.client.HTTPSConnection(
            self._endpoint.host, port=self._endpoint.port, timeout=self._timeout_seconds
        )
        try:
            connection.request(method, f"{self._endpoint.prefix}{path}", body=body, headers=dict(headers))
            response = connection.getresponse()
            return RawResponse(response.status, response.read())
        finally:
            connection.close()


def mask_value(text: str, value: str | None) -> str:
    """``text`` with every occurrence of ``value`` and of its header form replaced by ``MASK``.

    The header form is what git sends: the checkout step puts ``x-access-token:<value>`` in base64 into the
    credential header, so a hook or a trace that echoes the header would show the token otherwise. ``text`` is
    unchanged when there is no value.
    """
    if not value:
        return text
    header_form = base64.b64encode(f"{CHECKOUT_USER}:{value}".encode()).decode("ascii")
    return text.replace(value, MASK).replace(header_form, MASK)


def _decode(body: bytes) -> Any:
    """The JSON in ``body``, or None when it is not JSON; a caller that needs a field then fails on it."""
    try:
        return json.loads(body)
    except (ValueError, RecursionError, MemoryError):
        return None


def _query(path: str, params: Mapping[str, str | int]) -> str:
    return f"{path}?{urlencode(params)}"


class ApiResponse:
    """An answer of the API: its request, status and decoded JSON (None when the body was not JSON)."""

    def __init__(self, client: GitHubClient, method: str, path: str, status: int, payload: Any) -> None:
        self._client = client
        self.method = method
        self.path = path
        self.status = status
        self.payload = payload

    @property
    def message(self) -> str:
        """The ``message`` GitHub gave, with the token masked, or ``NO_MESSAGE``."""
        text = self.payload.get("message") if isinstance(self.payload, dict) else None
        return self._client.mask(text) if isinstance(text, str) else NO_MESSAGE

    def fail(self, message: str) -> GitHubError:
        """The API error for this response (E-GATE-14 or E-PUB-07), with ``message``."""
        return self._client.failure(self.status, self.method, self.path, message)

    def ensure_ok(self) -> ApiResponse:
        """This response when its status is 200, else raise the API error with GitHub's message."""
        if self.status != HTTP_OK:
            raise self.fail(self.message)
        return self

    def pick(self, node: object, *keys: str, kind: type | tuple[type, ...]) -> Any:
        """Follow ``keys`` into ``node`` and return the value if it is a ``kind``, else raise the API error.

        A missing key reads as None, so ``kind`` containing ``type(None)`` accepts an absent field.
        """
        for key in keys:
            node = node.get(key) if isinstance(node, dict) else None
        if not isinstance(node, kind):
            raise self.fail(f'unexpected response: "{".".join(keys) or "body"}" is missing or has the wrong type')
        return node

    def value(self, *keys: str, kind: type | tuple[type, ...]) -> Any:
        """``pick`` from the response body."""
        return self.pick(self.payload, *keys, kind=kind)

    def commit_id(self, *keys: str) -> str:
        """The 40-hex commit id at ``keys`` of the body, else raise the API error: it goes into request paths."""
        sha: str = self.value(*keys, kind=str)
        if COMMIT_ID.fullmatch(sha) is None:
            raise self.fail(f'unexpected response: "{".".join(keys)}" is not a commit id')
        return sha


class GitHubClient:
    """Sends requests through a transport with the token, and masks the token in every error text it builds.

    ``api_error`` is the catalog entry of the errors it builds: E-GATE-14 for ``merge``, E-PUB-07 for ``publish``.
    """

    def __init__(self, transport: Transport, token: str, api_error: Entry = API_ERROR) -> None:
        self._transport = transport
        self._token = token
        self._api_error = api_error

    def mask(self, text: str) -> str:
        return mask_value(text, self._token)

    def failure(self, status: int, method: str, path: str, message: str) -> GitHubError:
        return GitHubError(
            self._api_error, status=status, method=method, path=self.mask(path), message=self.mask(message)
        )

    def request(self, method: str, path: str, body: bytes | None = None) -> ApiResponse:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": PROG,
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            raw = self._transport.send(method, path, headers, body)
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise self.failure(HTTP_NO_STATUS, method, path, f"request failed: {exc}") from None
        return ApiResponse(self, method, path, raw.status, _decode(raw.body))

    def get(self, path: str) -> ApiResponse:
        return self.request("GET", path)

    def put(self, path: str, payload: Mapping[str, object]) -> ApiResponse:
        return self._send_json("PUT", path, payload)

    def post(self, path: str, payload: Mapping[str, object]) -> ApiResponse:
        return self._send_json("POST", path, payload)

    def _send_json(self, method: str, path: str, payload: Mapping[str, object]) -> ApiResponse:
        return self.request(method, path, json.dumps(payload, separators=(",", ":")).encode("ascii"))

    def paginate(self, path: str, params: Mapping[str, str | int], *keys: str) -> Iterator[tuple[ApiResponse, object]]:
        """Every item of a paginated list, with the page response it came from.

        The list is the body, or the value at ``keys`` of it. A page with fewer than ``PAGE_SIZE`` items is the last.
        """
        page = 1
        while True:
            response = self.get(_query(path, {**params, "per_page": PAGE_SIZE, "page": page})).ensure_ok()
            items: list[object] = response.value(*keys, kind=list)
            for item in items:
                yield response, item
            if len(items) < PAGE_SIZE:
                return
            page += 1


# ---------------------------------------------------------------------------
# Output: stdout and stderr lines, annotations and the job summary
# ---------------------------------------------------------------------------


class Reporter:
    """Prints the checklist, the messages, the annotations and the summary; every line has the token masked.

    It reads ``GITHUB_ACTIONS``, the summary file's path and the token from the environment it is given.
    ``heading`` is the first line of the summary it writes.
    """

    def __init__(self, environ: Mapping[str, str], heading: str) -> None:
        self._annotate = environ.get(ACTIONS_VARIABLE) == "true"
        self._summary_path = environ.get(SUMMARY_VARIABLE) or None
        self._token = environ.get(TOKEN_VARIABLE)
        self._heading = heading
        self._rows: list[tuple[str, str]] = []
        self._result_at: int | None = None

    def say(self, line: str) -> None:
        print(mask_value(line, self._token))

    def passed(self, check: str) -> None:
        self.say(f"ok {check}")

    def info(self, entry: Entry, **fields: object) -> None:
        """Print an I- message of the catalog on stdout."""
        self.say(entry.template.format(**fields))

    def warn(self, entry: Entry, **fields: object) -> None:
        message = entry.template.format(**fields)
        self._complain(message)
        if self._annotate:
            self.say(f"::warning::{escape_annotation(f'{entry.gate_id} {message}')}")

    def refuse(self, error: GateError) -> None:
        self._complain(str(error))
        if self._annotate:
            self.say(f"::error::{escape_annotation(error.annotation_text)}")

    def row(self, field: str, value: str) -> None:
        """Record a summary row; the rows appear in the order they are recorded."""
        self._rows.append((field, value))

    def mark_result(self) -> None:
        """Put the ``Result`` row of the summary at this point of the rows; without a mark it comes last."""
        self._result_at = len(self._rows)

    def write_summary(self, result: str) -> bool:
        """Append the summary table to ``GITHUB_STEP_SUMMARY`` when it is set; False when that fails.

        A failure prints one ``error: cannot write ...`` line. What it does to the exit code is the caller's decision.
        """
        if self._summary_path is None:
            return True
        rows = list(self._rows)
        rows.insert(len(rows) if self._result_at is None else self._result_at, (RESULT_FIELD, result))
        table = "".join(f"| {field} | {_cell(mask_value(value, self._token))} |\n" for field, value in rows)
        try:
            with Path(self._summary_path).open("a", encoding="utf-8") as summary:
                summary.write(f"{self._heading}\n| Field | Value |\n|---|---|\n{table}\n")
        except OSError as exc:
            self._complain(
                SUMMARY_ERROR.format(variable=SUMMARY_VARIABLE, path=self._summary_path, reason=exc.strerror)
            )
            return False
        return True

    def _complain(self, line: str) -> None:
        print(mask_value(line, self._token), file=sys.stderr)


def _cell(text: str) -> str:
    """``text`` with line breaks made spaces and every character Markdown would read as markup escaped.

    It stays inside its table cell: a row is one line, and git's own text (a refused push) spans several.
    """
    return MARKDOWN_SPECIAL.sub(r"\\\1", LINE_BREAKS.sub(" ", text))


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


class Requirement(NamedTuple):
    """A required check: its context name and the app that must report it (None: any app)."""

    context: str
    integration_id: int | None


class CheckRun(NamedTuple):
    """The fields of a check run the gate reads."""

    id: int
    name: str
    status: str
    conclusion: str | None
    app_id: int | None


class PullRequest(NamedTuple):
    """The fields of a pull request the gate reads."""

    state: str
    merged: bool
    draft: bool
    base: str
    head_sha: str
    title: str


def _latest_run(runs: Sequence[CheckRun], requirement: Requirement) -> CheckRun | None:
    """The run named ``requirement.context`` with the highest id, from the required app (any app when None)."""
    candidates = [
        run
        for run in runs
        if run.name == requirement.context
        and (requirement.integration_id is None or run.app_id == requirement.integration_id)
    ]
    return max(candidates, key=lambda run: run.id, default=None)


def _state(run: CheckRun | None) -> str:
    """``missing`` without a run, the conclusion of a completed run, else the status it is still in."""
    if run is None:
        return STATE_MISSING
    if run.status == STATUS_COMPLETED and run.conclusion is not None:
        return run.conclusion
    return run.status


class MergeGate:
    """Steps 1 to 10 of ``merge``: every read, then the one write."""

    def __init__(
        self,
        client: GitHubClient,
        reporter: Reporter,
        sleep: Callable[[float], None],
        args: argparse.Namespace,
    ) -> None:
        self._client = client
        self._reporter = reporter
        self._sleep = sleep
        self._repo: str = args.repo
        self._number: int = args.pr
        self._base: str = args.base
        self._run_url: str | None = args.run_url
        self._dry_run: bool = args.dry_run
        self._pyproject: Path = args.pyproject
        self._pull_path = f"/repos/{self._repo}/pulls/{self._number}"

    def run(self) -> str:
        """Run every step, raising GateError on the first failure; return the summary's result text."""
        pull = self._read_pull_request()
        self._reporter.row("Head", pull.head_sha[:SHA_DISPLAY_LENGTH])
        self._require_open_ready_and_based(pull)
        final_title = self._validated_title(pull.title)
        self._reporter.row("Commit title", final_title)
        requirements = self._requirements(pull.head_sha)
        self._require_green(pull.head_sha, requirements)
        self._require_mergeable()
        if self._dry_run:
            self._reporter.say(f"dry run: would merge PR #{self._number} as: {final_title}")
            return RESULT_DRY_RUN
        merge_sha = self._squash_merge(pull.head_sha, final_title)
        self._verify_subject(merge_sha, final_title)
        sha7 = merge_sha[:SHA_DISPLAY_LENGTH]
        self._reporter.say(f"merged PR #{self._number} as {sha7}: {final_title}")
        return RESULT_MERGED.format(sha7=sha7)

    def _read_pull_request(self) -> PullRequest:
        """Step 1."""
        response = self._client.get(self._pull_path)
        if response.status == HTTP_NOT_FOUND:
            raise RefusalError(NOT_FOUND, number=self._number, repo=self._repo)
        response.ensure_ok()
        pull = PullRequest(
            state=response.value("state", kind=str),
            merged=response.value("merged", kind=bool),
            draft=response.value("draft", kind=bool),
            base=response.value("base", "ref", kind=str),
            head_sha=response.commit_id("head", "sha"),
            title=response.value("title", kind=str),
        )
        self._reporter.passed(CHECK_EXISTS)
        return pull

    def _require_open_ready_and_based(self, pull: PullRequest) -> None:
        """Step 2."""
        if pull.merged or pull.state != "open":
            raise RefusalError(NOT_OPEN, number=self._number, state="merged" if pull.merged else pull.state)
        self._reporter.passed(CHECK_OPEN)
        if pull.draft:
            raise RefusalError(IS_DRAFT, number=self._number)
        self._reporter.passed(CHECK_READY)
        if pull.base != self._base:
            raise RefusalError(WRONG_BASE, number=self._number, actual=pull.base, base=self._base)
        self._reporter.passed(CHECK_BASE.format(base=self._base))

    def _validated_title(self, title: str) -> str:
        """Step 3: the title with the length limit, then the final squash subject without it."""
        try:
            rules = load_rules(self._pyproject)
        except ConfigError as exc:
            raise GateConfigError(CONFIG_ERROR, message=str(exc)) from exc
        final_title = f"{title} (#{self._number})"
        for candidate, enforce_length in ((title, True), (final_title, False)):
            verdict = validate(candidate, rules, enforce_length=enforce_length)
            if verdict.reason is not None:
                reason = verdict.reason.removeprefix(TITLE_REASON_PREFIX)
                raise RefusalError(BAD_TITLE, number=self._number, reason=reason)
        self._reporter.passed(CHECK_TITLE)
        return final_title

    def _requirements(self, head_sha: str) -> list[Requirement]:
        """Step 4: the ruleset's required checks plus one test check per Python version the head declares."""
        ruleset = self._ruleset_checks()
        if not ruleset:
            raise RefusalError(NO_REQUIRED_CHECKS, base=self._base)
        self._reporter.passed(CHECK_RULESET)
        declared = self._declared_checks(head_sha)
        named = {requirement.context for requirement in ruleset}
        for requirement in declared:
            if requirement.context not in named:
                self._reporter.warn(DECLARED_NOT_REQUIRED, context=requirement.context, base=self._base)
        self._reporter.passed(CHECK_PYTHON)
        return [*ruleset, *(requirement for requirement in declared if requirement not in ruleset)]

    def _ruleset_checks(self) -> list[Requirement]:
        """Every check of every ``required_status_checks`` rule that applies to the base branch, once each."""
        path = f"/repos/{self._repo}/rules/branches/{quote(self._base, safe='')}"
        found: list[Requirement] = []
        for response, rule in self._client.paginate(path, {}):
            if response.pick(rule, "type", kind=str) != RULE_STATUS_CHECKS:
                continue
            for check in response.pick(rule, "parameters", RULE_STATUS_CHECKS, kind=list):
                requirement = Requirement(
                    response.pick(check, "context", kind=str),
                    response.pick(check, "integration_id", kind=(int, type(None))),
                )
                if requirement not in found:
                    found.append(requirement)
        return found

    def _declared_checks(self, head_sha: str) -> list[Requirement]:
        """The test check of every Python version the head's pyproject.toml declares, or raise E-GATE-15."""
        try:
            versions = parse_python_versions(self._head_pyproject(head_sha), source=HEAD_PYPROJECT)
        except PythonVersionsError as exc:
            reason = str(exc).removeprefix(PYTHON_VERSIONS_ERROR_PREFIX)
            raise RefusalError(NO_PYTHON_CHECKS, sha7=head_sha[:SHA_DISPLAY_LENGTH], reason=reason) from exc
        return [Requirement(TESTS_CONTEXT.format(version=version), ACTIONS_APP_ID) for version in versions]

    def _head_pyproject(self, head_sha: str) -> str:
        """The text of pyproject.toml at ``head_sha``, or raise PythonVersionsError with the reason it cannot be read.

        The API wraps the base64 in newlines, so it is decoded without validation.
        """
        response = self._client.get(_query(f"/repos/{self._repo}/contents/{HEAD_PYPROJECT}", {"ref": head_sha}))
        if response.status == HTTP_NOT_FOUND:
            raise _unreadable("not found")
        payload = response.ensure_ok().payload
        if not isinstance(payload, dict) or payload.get("type") != "file":
            raise _unreadable("not a file")
        content = payload.get("content")
        if payload.get("encoding") != "base64" or not isinstance(content, str):
            raise _unreadable("no base64 content")
        try:
            raw = base64.b64decode(content)
        except ValueError as exc:  # binascii.Error, or text that is not ASCII
            raise _unreadable(f"invalid base64 ({exc})") from exc
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _unreadable(f"not valid UTF-8 ({exc.reason})") from exc

    def _require_green(self, head_sha: str, requirements: Sequence[Requirement]) -> None:
        """Step 5: every required check has a good conclusion on the head commit."""
        path = f"/repos/{self._repo}/commits/{head_sha}/check-runs"
        runs = [
            CheckRun(
                id=response.pick(raw, "id", kind=int),
                name=response.pick(raw, "name", kind=str),
                status=response.pick(raw, "status", kind=str),
                conclusion=response.pick(raw, "conclusion", kind=(str, type(None))),
                app_id=response.pick(raw, "app", "id", kind=(int, type(None))),
            )
            for response, raw in self._client.paginate(path, {"filter": "latest"}, "check_runs")
        ]
        states = [(requirement, _state(_latest_run(runs, requirement))) for requirement in requirements]
        failing = [f"{requirement.context}: {state}" for requirement, state in states if state not in GOOD_CONCLUSIONS]
        self._reporter.row("Required checks", f"{len(states) - len(failing)} of {len(states)} green")
        if failing:
            raise RefusalError(CHECKS_NOT_GREEN, sha7=head_sha[:SHA_DISPLAY_LENGTH], failures="; ".join(failing))
        self._reporter.passed(CHECK_GREEN)

    def _require_mergeable(self) -> None:
        """Step 6: read the pull request until mergeability is computed, at most MERGEABLE_POLL_ATTEMPTS times."""
        for attempt in range(MERGEABLE_POLL_ATTEMPTS):
            if attempt:
                self._sleep(MERGEABLE_POLL_DELAY_SECONDS)
            mergeable = self._client.get(self._pull_path).ensure_ok().value("mergeable", kind=(bool, type(None)))
            if mergeable is False:
                raise RefusalError(CONFLICTS, number=self._number, base=self._base)
            if mergeable:
                self._reporter.passed(CHECK_MERGEABLE)
                return
        raise RefusalError(MERGEABLE_UNKNOWN, number=self._number, attempts=MERGEABLE_POLL_ATTEMPTS)

    def _squash_merge(self, head_sha: str, final_title: str) -> str:
        """Step 8: the one write. The head is pinned, so a push since step 1 answers 409. Returns the merge commit."""
        body = f"{COMMIT_BODY}: {self._run_url}" if self._run_url else f"{COMMIT_BODY}."
        response = self._client.put(
            f"{self._pull_path}/merge",
            {"merge_method": MERGE_METHOD, "sha": head_sha, "commit_title": final_title, "commit_message": body},
        )
        if response.status == HTTP_CONFLICT:
            raise GitHubError(HEAD_CHANGED, number=self._number)
        if response.status in HTTP_REJECTED:
            raise GitHubError(MERGE_REJECTED, status=response.status, message=response.message)
        response.ensure_ok()
        if not response.value("merged", kind=bool):
            raise response.fail('unexpected response: "merged" is not true')
        return response.commit_id("sha")

    def _verify_subject(self, merge_sha: str, final_title: str) -> None:
        """Step 9: the first line of the merged commit's message equals the title that was planned."""
        commit = self._client.get(f"/repos/{self._repo}/commits/{merge_sha}").ensure_ok()
        # Not splitlines(): the title may hold U+2028, which the validator accepts and splitlines would cut at.
        subject = commit.value("commit", "message", kind=str).split("\n", 1)[0]
        if subject != final_title:
            raise PostMergeError(
                SUBJECT_MISMATCH, sha7=merge_sha[:SHA_DISPLAY_LENGTH], actual=subject, expected=final_title
            )
        self._reporter.passed(CHECK_SUBJECT)


def _unreadable(reason: str) -> PythonVersionsError:
    """The error ``python_versions`` would raise for a pyproject.toml that cannot be read."""
    return PythonVersionsError(f"{PYTHON_VERSIONS_ERROR_PREFIX}cannot read {HEAD_PYPROJECT}: {reason}")


# ---------------------------------------------------------------------------
# publish: git, the release configuration and the release commit guard (spec 1 section 4.4)
# ---------------------------------------------------------------------------


def _text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


class GitResult(NamedTuple):
    """What a git command printed and the code it exited with."""

    code: int
    out: str
    err: str


class Git:
    """Runs git in the current directory. A git that cannot run is a configuration error (exit 3).

    ``run`` returns a failing command's result for the caller to judge. ``output`` is for a command that must
    succeed: a failure raises with git's own text, so no step goes on with an answer git did not give.
    """

    def run(self, *args: str) -> GitResult:
        try:
            # Bytes, decoded here: text mode would turn a carriage return in a commit message into a line end.
            done = subprocess.run(["git", *args], capture_output=True, timeout=GIT_TIMEOUT_SECONDS, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise GateConfigError(GIT_FAILED, command=args[0], reason=str(exc)) from exc
        return GitResult(done.returncode, _text(done.stdout), _text(done.stderr))

    def output(self, *args: str) -> str:
        result = self.run(*args)
        if result.code != 0:
            raise GateConfigError(GIT_FAILED, command=args[0], reason=f"exit {result.code}: {result.err.strip()}")
        return result.out


def _printable(text: str) -> str:
    """``text`` with every character that is not printable written as its escape, so it stays on one line.

    A commit subject or a file name comes from the repository; one that held a line break could otherwise start
    a workflow command in the log.
    """
    return "".join(char if char.isprintable() else char.encode("unicode_escape").decode("ascii") for char in text)


def _first_line(message: str) -> str:
    # Not splitlines(): a subject may hold U+2028, which is text, not a line end.
    return message.split("\n", 1)[0]


class ReleaseConfig(NamedTuple):
    """What ``publish`` reads from pyproject.toml besides the title rules."""

    tracked: frozenset[str]
    package: str


def _node(data: Mapping[str, Any], *path: str) -> Any:
    """The value at ``path`` of nested tables, or None when a table on the way is missing or not a table."""
    node: Any = data
    for key in path:
        node = node.get(key) if isinstance(node, dict) else None
    return node


def _entry_file(entry: object) -> str | None:
    """The file of a ``path:rest`` entry, normalised, or None when the entry is not of that shape."""
    if not isinstance(entry, str):
        return None
    path, colon, _ = entry.partition(":")
    return posixpath.normpath(path) if colon and path else None


def _entry_files(release: Mapping[str, Any], key: str, *, minimum: int, expected: str) -> list[str]:
    """The files of the ``path:rest`` entries of ``release[key]``.

    ``version_toml`` entries are ``path:key`` and ``version_variables`` entries ``path:name[:format]``, so the file is
    what precedes the first colon. A missing key is an error only when ``minimum`` is above 0.
    """
    if key not in release:
        if minimum:
            raise GateConfigError(CONFIG_KEY_MISSING, table=RELEASE_TABLE, key=key)
        return []
    entries = release[key]
    # A value that is not a list counts as one invalid entry.
    files = [_entry_file(entry) for entry in entries] if isinstance(entries, list) else [None]
    valid = [name for name in files if name is not None]
    if len(valid) != len(files) or len(valid) < minimum:
        raise GateConfigError(CONFIG_KEY_INVALID, table=RELEASE_TABLE, key=key, expected=expected)
    return valid


def load_release_config(pyproject: Path) -> ReleaseConfig:
    """The files a release commit may touch, and the name of the package whose version uv.lock records.

    The tracked files are the ``version_toml`` files, the ``version_variables`` files (when present), the changelog
    file of ``[tool.semantic_release.changelog.default_templates]`` and ``uv.lock``. A missing or malformed key
    raises E-PUB-09. The caller has read the file with ``load_rules`` already, so it exists and is valid TOML.
    """
    with pyproject.open("rb") as handle:
        data = tomllib.load(handle)
    release = _node(data, "tool", "semantic_release")
    release = release if isinstance(release, dict) else {}
    toml_files = _entry_files(release, "version_toml", minimum=1, expected='a list of "path:key" strings')
    variable_files = _entry_files(release, "version_variables", minimum=0, expected='a list of "path:name" strings')
    templates = _node(release, "changelog", "default_templates")
    if not isinstance(templates, dict) or "changelog_file" not in templates:
        raise GateConfigError(CONFIG_KEY_MISSING, table=RELEASE_TABLE, key=CHANGELOG_KEY)
    changelog = templates["changelog_file"]
    if not isinstance(changelog, str) or not changelog:
        raise GateConfigError(CONFIG_KEY_INVALID, table=RELEASE_TABLE, key=CHANGELOG_KEY, expected="a file path string")
    package = _node(data, "project", "name")
    if not isinstance(package, str) or not package:
        raise GateConfigError(CONFIG_KEY_MISSING, table=PROJECT_TABLE, key="name")
    tracked = {*toml_files, *variable_files, posixpath.normpath(changelog), LOCK_FILE}
    return ReleaseConfig(frozenset(tracked), package)


class RawChange(NamedTuple):
    """One path that differs between two commits, with its git mode on each side (``000000``: no entry)."""

    old_mode: str
    new_mode: str
    path: str

    @property
    def edits_content(self) -> bool:
        """Whether the change is an edit of a regular file's content: the same file mode before and after.

        A new or deleted file, a change of mode (the executable bit), of type (a symlink) or a gitlink (a submodule
        entry) is not.
        """
        return self.old_mode == self.new_mode and self.old_mode in REGULAR_MODES


def _raw_change(meta: str, path: str) -> RawChange:
    """The change of ``path`` that a ``diff-tree --raw`` field (``:<old mode> <new mode> <ids> <status>``) describes."""
    old_mode, new_mode, *_ = meta.removeprefix(":").split(" ")
    return RawChange(old_mode, new_mode, path)


def _listed(change: RawChange, tracked: frozenset[str]) -> str:
    """A refused change as the E-PUB-04 message lists it: the name, with the modes when the file is a tracked one."""
    name = _printable(change.path)
    if change.path not in tracked:
        return name
    return MODE_CHANGE.format(name=name, old=change.old_mode, new=change.new_mode)


def _package_entries(lock: Mapping[str, Any], package: str) -> list[dict[str, Any]]:
    """The ``[[package]]`` tables of a parsed uv.lock named ``package``; the dicts are the lock's own."""
    packages = lock.get("package")
    entries = packages if isinstance(packages, list) else []
    return [entry for entry in entries if isinstance(entry, dict) and entry.get("name") == package]


def _one_line_replaced(old: str, new: str) -> bool:
    """Whether ``new`` is ``old`` with exactly one line replaced: as many lines, and one of them is different.

    Counted here, not by ``git diff --numstat``: that prints ``-`` for a file that has a ``-diff`` or ``binary``
    attribute, and ``--text`` does not change it.
    """
    old_lines, new_lines = old.split("\n"), new.split("\n")
    return len(old_lines) == len(new_lines) and sum(a != b for a, b in zip(old_lines, new_lines, strict=True)) == 1


def _lock_differs_only_in_version(package: str, old_text: str, new_text: str, tag: str) -> bool:
    """Whether the two locks parse and differ only in the version of ``package``, which is ``tag`` in the new one."""
    try:
        old, new = tomllib.loads(old_text), tomllib.loads(new_text)
    except tomllib.TOMLDecodeError:
        return False
    old_entries, new_entries = _package_entries(old, package), _package_entries(new, package)
    if len(old_entries) != 1 or len(new_entries) != 1 or new_entries[0].get("version") != tag:
        return False
    restored = copy.deepcopy(new)
    _package_entries(restored, package)[0]["version"] = old_entries[0].get("version")
    return restored == old


def _version_key(tag: str) -> tuple[int, ...]:
    return tuple(int(part) for part in tag.split("."))


def _already_exists(payload: object) -> bool:
    """Whether a 422 body carries the ``already_exists`` error code of a repeated release creation."""
    errors = payload.get("errors") if isinstance(payload, dict) else None
    return isinstance(errors, list) and any(
        isinstance(error, dict) and error.get("code") == ALREADY_EXISTS for error in errors
    )


class Ensured(NamedTuple):
    """The outcome of step 6: the tag looked at (None without version tags) and what became of its release."""

    tag: str | None
    state: str


STATE_NO_TAGS = "no version tags"
STATE_PRE_PIPELINE = "predates the pipeline"
STATE_EXISTS = "exists"
STATE_CREATED = "created"
STATE_WOULD_CREATE = "would create"


class Publisher:
    """Steps 1 to 7 of ``publish``: read the state, guard the release commit, push once, ensure the release."""

    def __init__(
        self,
        client: GitHubClient,
        reporter: Reporter,
        git: Git,
        args: argparse.Namespace,
        environ: Mapping[str, str],
    ) -> None:
        self._client = client
        self._reporter = reporter
        self._git = git
        self._repo: str = args.repo
        self._before: str = args.before
        self._branch: str = args.branch
        self._remote: str = args.remote
        self._dry_run: bool = args.dry_run
        self._pyproject: Path = args.pyproject
        self._server = environ.get(SERVER_URL_VARIABLE, DEFAULT_SERVER_URL)

    def run(self) -> str:
        """Run every step, raising GateError on the first failure; return the summary's result text."""
        try:
            rules = load_rules(self._pyproject)
        except ConfigError as exc:
            raise GateConfigError(PUBLISH_RULES_ERROR, message=str(exc)) from exc
        config = load_release_config(self._pyproject)
        head = self._git.output("rev-parse", "--verify", "HEAD^{commit}").strip()
        before = self._resolve_before(head)
        self._reporter.row("Starting commit", before[:SHA_DISPLAY_LENGTH])
        self._reporter.mark_result()
        warnings = self._warn_about_subjects(rules, before, head)
        tags = self._version_tags(head)
        pushed: str | None = None
        if head == before:
            self._say_nothing_to_push(tags)
        else:
            pushed = self._guard_release_commit(config, before, head)
            self._push(pushed)
        ensured = self._ensure_release(tags)
        return self._finish(pushed, ensured, warnings)

    def _resolve_before(self, head: str) -> str:
        """Step 1: ``--before`` as a full commit id, which must be HEAD or an ancestor of it (E-PUB-10)."""
        resolved = self._git.run("rev-parse", "--verify", "--quiet", f"{self._before}^{{commit}}")
        if resolved.code == 0:
            before = resolved.out.strip()
            if self._git.run("merge-base", "--is-ancestor", before, head).code == 0:
                return before
        raise RefusalError(NOT_ANCESTOR, before=self._before)

    def _version_tags(self, rev: str) -> list[str]:
        """The ``X.Y.Z`` tags merged into ``rev``, newest version first. Annotated and lightweight tags both count."""
        listed = self._git.output("tag", "--list", "--merged", rev).splitlines()
        return sorted((tag for tag in listed if VERSION_TAG.fullmatch(tag)), key=_version_key, reverse=True)

    def _warn_about_subjects(self, rules: TitleRules, before: str, head: str) -> int:
        """Step 2: W-PUB-01 for each commit after the newest version tag reachable from ``before``, oldest first.

        Returns how many it warned about. Without a version tag there is no starting point and nothing is checked.
        """
        tags = self._version_tags(before)
        if not tags:
            return 0
        listing = self._git.output("log", "--reverse", "-z", "--format=%H%n%B", f"refs/tags/{tags[0]}..{head}")
        warned = 0
        for record in filter(None, listing.split("\0")):
            sha, _, message = record.partition("\n")
            subject = _first_line(message)
            if validate(subject, rules, enforce_length=False).reason is not None:
                self._reporter.warn(
                    NOT_CONVENTIONAL,
                    sha7=sha[:SHA_DISPLAY_LENGTH],
                    branch=self._branch,
                    tag=tags[0],
                    subject=_printable(subject),
                )
                warned += 1
        return warned

    def _say_nothing_to_push(self, tags: Sequence[str]) -> None:
        """Step 3: HEAD is where it was before PSR ran, so PSR created nothing."""
        if self._dry_run:
            self._reporter.say(DRY_RUN_NOTHING_TO_PUSH)
        else:
            self._reporter.info(NO_RELEASE, tag=tags[0] if tags else NO_TAG_TEXT)

    def _guard_release_commit(self, config: ReleaseConfig, before: str, head: str) -> str:
        """Step 4: the one commit on top of ``before`` is a release commit with its tag. Returns the tag."""
        count = int(self._git.output("rev-list", "--count", f"{before}..{head}").strip())
        if count != 1:
            raise RefusalError(NOT_ONE_COMMIT, before7=before[:SHA_DISPLAY_LENGTH], count=count)
        subject = _first_line(self._git.output("log", "-1", "--format=%B", head))
        match = RELEASE_SUBJECT_PATTERN.fullmatch(subject)
        if match is None:
            raise RefusalError(BAD_RELEASE_SUBJECT, subject=_printable(subject))
        tag = match[1]
        # ^{commit}: an annotated tag names a tag object, so the commit it points at is what is compared.
        peeled = self._git.run("rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}")
        if peeled.out.strip() != head:
            raise RefusalError(TAG_NOT_ON_HEAD, tag=tag, head7=head[:SHA_DISPLAY_LENGTH])
        changes = self._raw_changes(before, head)
        refused = sorted(
            (change for change in changes if change.path not in config.tracked or not change.edits_content),
            key=lambda change: change.path,
        )
        if refused:
            raise RefusalError(UNTRACKED_FILES, files=", ".join(_listed(change, config.tracked) for change in refused))
        if any(change.path == LOCK_FILE for change in changes):
            self._guard_lock(config.package, before, head, tag)
        return tag

    def _raw_changes(self, before: str, head: str) -> list[RawChange]:
        """Every path that differs between ``before`` and ``head``, with its mode on each side.

        This is plumbing, so it reports a mode or type change that has no content change. ``--ignore-submodules=none``
        is needed: otherwise git leaves out a gitlink that ``.gitmodules`` or ``diff.ignoreSubmodules`` says to ignore.
        ``--no-renames`` pins what plumbing does by default, a rename is a delete and an add, so a change has one path.
        """
        output = self._git.output(
            "diff-tree", "-r", "--raw", "-z", "--no-renames", "--ignore-submodules=none", before, head
        )
        # With -z each change is two NUL-ended fields: ``:<old mode> <new mode> <old id> <new id> <status>``, the path.
        fields = output.split("\0")[:-1]
        return [_raw_change(meta, path) for meta, path in zip(fields[0::2], fields[1::2], strict=True)]

    def _guard_lock(self, package: str, before: str, head: str, tag: str) -> None:
        """Step 4.5: uv.lock changed in exactly one line, and only the package's version differs."""
        old = self._git.output("show", f"{before}:{LOCK_FILE}")
        new = self._git.output("show", f"{head}:{LOCK_FILE}")
        if not _one_line_replaced(old, new) or not _lock_differs_only_in_version(package, old, new, tag):
            raise RefusalError(LOCK_CHANGED, package=package)

    def _push(self, tag: str) -> None:
        """Step 5: one atomic push of the branch and the tag, so a refusal of either leaves both as they were."""
        if self._dry_run:
            self._reporter.say(DRY_RUN_WOULD_PUSH.format(branch=self._branch, tag=tag))
            return
        pushed = self._git.run("push", "--atomic", self._remote, f"HEAD:refs/heads/{self._branch}", f"refs/tags/{tag}")
        if pushed.code != 0:
            raise GitHubError(PUSH_FAILED, branch=self._branch, tag=tag, stderr=pushed.err.strip())
        self._reporter.info(RELEASED, tag=tag, branch=self._branch)

    def _ensure_release(self, tags: Sequence[str]) -> Ensured:
        """Step 6: the newest version tag has a GitHub release, unless it predates the pipeline."""
        if not tags:
            return Ensured(None, STATE_NO_TAGS)
        newest = tags[0]
        # ^{commit}: the commit an annotated or a lightweight tag points at.
        subject = _first_line(self._git.output("log", "-1", "--format=%B", f"refs/tags/{newest}^{{commit}}"))
        if subject != RELEASE_SUBJECT.format(version=newest):
            self._reporter.info(PRE_PIPELINE, tag=newest)
            return Ensured(newest, STATE_PRE_PIPELINE)
        lookup = self._client.get(f"/repos/{self._repo}/releases/tags/{newest}")
        if lookup.status == HTTP_OK:
            self._reporter.info(RELEASE_EXISTS, tag=newest)
            return Ensured(newest, STATE_EXISTS)
        if lookup.status != HTTP_NOT_FOUND:
            raise lookup.fail(lookup.message)
        if self._dry_run:
            self._reporter.say(DRY_RUN_WOULD_CREATE.format(tag=newest))
            return Ensured(newest, STATE_WOULD_CREATE)
        return Ensured(newest, self._create_release(newest, tags[1] if len(tags) > 1 else None))

    def _create_release(self, tag: str, previous: str | None) -> str:
        """Generate the notes against the next older version tag and create the release. Returns the state."""
        notes_request: dict[str, object] = {"tag_name": tag}
        if previous is not None:
            notes_request["previous_tag_name"] = previous
        notes = self._client.post(f"/repos/{self._repo}/releases/generate-notes", notes_request).ensure_ok()
        created = self._client.post(
            f"/repos/{self._repo}/releases",
            {
                "tag_name": tag,
                "name": tag,
                "body": notes.value("body", kind=str),
                "draft": False,
                "prerelease": False,
                "make_latest": "true",
            },
        )
        if created.status == HTTP_CREATED:
            self._reporter.info(RELEASE_CREATED, tag=tag)
            return STATE_CREATED
        if created.status == HTTP_UNPROCESSABLE and _already_exists(created.payload):
            self._reporter.info(RELEASE_EXISTS, tag=tag)
            return STATE_EXISTS
        raise created.fail(created.message)

    def _finish(self, pushed: str | None, ensured: Ensured, warnings: int) -> str:
        """Step 7: record the rest of the summary rows and return the result text."""
        url = RELEASE_URL.format(server=self._server, repo=self._repo, tag=ensured.tag)
        self._reporter.row("Tag", NONE_TEXT if ensured.tag is None else ensured.tag)
        release_cell = {
            STATE_EXISTS: url,
            STATE_CREATED: url,
            STATE_WOULD_CREATE: WOULD_CREATE_ROW.format(url=url),
        }.get(ensured.state, NONE_TEXT)
        self._reporter.row("GitHub release", release_cell)
        if ensured.tag is not None and ensured.state == STATE_PRE_PIPELINE:
            self._reporter.row("Reconcile", RECONCILE_ROW.format(tag=ensured.tag))
        self._reporter.row("Warnings", WARNINGS_ROW.format(count=warnings) if warnings else NONE_TEXT)
        if self._dry_run:
            return RESULT_PUBLISH_DRY_RUN
        if pushed is not None:
            return RESULT_RELEASED.format(tag=pushed)
        if ensured.state == STATE_CREATED:
            return RESULT_CREATED.format(tag=ensured.tag)
        return NO_RELEASE.template.format(tag=NO_TAG_TEXT if ensured.tag is None else ensured.tag)


# ---------------------------------------------------------------------------
# The command line
# ---------------------------------------------------------------------------

# --help is the Section 14.2 text at any terminal width: argparse would otherwise wrap the usage line and
# the option help to the terminal, so both are fixed here (the usage lines are given, and RawTextHelpFormatter
# does not wrap the help texts).
_MERGE_USAGE = (
    f"{PROG} merge [-h] --repo OWNER/NAME --pr N [--base BRANCH] [--run-url URL] [--dry-run] [--pyproject PATH]"
)
_PUBLISH_USAGE = (
    f"{PROG} publish [-h] --repo OWNER/NAME --before SHA [--branch BRANCH] [--remote NAME] [--dry-run] "
    "[--pyproject PATH]"
)
_HELP_WIDTH = 80
_MERGE_EXIT_CODES = (
    "exit codes: 0 merged or would merge, 1 refused, 2 usage, 3 config, 4 GitHub error, 5 post-merge check failed"
)
_PUBLISH_EXIT_CODES = "exit codes: 0 done, 1 guard failed, 2 usage, 3 config, 4 push or GitHub error"


def _checked(pattern: re.Pattern[str], expected: str) -> Callable[[str], str]:
    """An argparse ``type`` that accepts only text that ``pattern`` matches completely."""

    def check(text: str) -> str:
        if pattern.fullmatch(text) is None:
            raise argparse.ArgumentTypeError(f"must be {expected}, got {text!r}")
        return text

    return check


_pull_number_text = _checked(PULL_NUMBER, "a positive integer")


def _pull_number(text: str) -> int:
    return int(_pull_number_text(text))


_remote_name = _checked(REMOTE_NAME, 'a remote name (letters, digits and "_", "." "/" "-" after the first character)')


def _add_repo(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repo",
        required=True,
        type=_checked(REPOSITORY, "OWNER/NAME"),
        metavar="OWNER/NAME",
        help="repository, for example matthew-dresden/devbench",
    )


def _add_pyproject(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--pyproject",
        type=Path,
        default=DEFAULT_PYPROJECT,
        metavar="PATH",
        help=f"path to pyproject.toml (default: {DEFAULT_PYPROJECT})",
    )


def _build_parser() -> argparse.ArgumentParser:
    formatter = functools.partial(argparse.RawTextHelpFormatter, width=_HELP_WIDTH)
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="Merge gate and release publisher for main. Needs GH_TOKEN.",
        formatter_class=formatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    merge = commands.add_parser(
        "merge",
        usage=_MERGE_USAGE,
        help="validate a PR and squash-merge it into main",
        epilog=_MERGE_EXIT_CODES,
        formatter_class=formatter,
    )
    _add_repo(merge)
    merge.add_argument("--pr", required=True, type=_pull_number, metavar="N", help="pull request number")
    merge.add_argument(
        "--base",
        default=DEFAULT_BASE,
        type=_checked(BRANCH, "a branch name without whitespace or control characters"),
        metavar="BRANCH",
        help=f"branch the gate merges into (default: {DEFAULT_BASE})",
    )
    merge.add_argument(
        "--run-url",
        type=_checked(RUN_URL, "an https URL without whitespace or control characters"),
        metavar="URL",
        help="workflow run URL written into the commit body",
    )
    merge.add_argument(
        "--dry-run",
        action="store_true",
        help="run every check and print the planned commit; do not merge",
    )
    _add_pyproject(merge)
    publish = commands.add_parser(
        "publish",
        usage=_PUBLISH_USAGE,
        help="push the release commit and tag atomically and ensure the GitHub release",
        epilog=_PUBLISH_EXIT_CODES,
        formatter_class=formatter,
    )
    _add_repo(publish)
    publish.add_argument(
        "--before",
        required=True,
        type=_checked(COMMIT_ID_PREFIX, "a commit id of 7 to 40 lowercase hex digits"),
        metavar="SHA",
        help="commit HEAD pointed at before python-semantic-release ran",
    )
    publish.add_argument(
        "--branch",
        default=DEFAULT_BASE,
        type=_checked(BRANCH, "a branch name without whitespace or control characters"),
        metavar="BRANCH",
        help=f"branch to push (default: {DEFAULT_BASE})",
    )
    publish.add_argument(
        "--remote",
        default=DEFAULT_REMOTE,
        type=_remote_name,
        metavar="NAME",
        help=f"git remote (default: {DEFAULT_REMOTE})",
    )
    publish.add_argument("--dry-run", action="store_true", help="check and print; push nothing and create nothing")
    _add_pyproject(publish)
    return parser


@dataclass(frozen=True)
class RunContext:
    """What a command needs besides its client and reporter: the parsed arguments, the environment and the sleep."""

    args: argparse.Namespace
    environ: Mapping[str, str]
    sleep: Callable[[float], None]


def _run_merge(client: GitHubClient, reporter: Reporter, context: RunContext) -> str:
    return MergeGate(client, reporter, context.sleep, context.args).run()


def _run_publish(client: GitHubClient, reporter: Reporter, context: RunContext) -> str:
    return Publisher(client, reporter, Git(), context.args, context.environ).run()


class Command(NamedTuple):
    """What differs between the subcommands: the summary heading, the two catalog entries and the run."""

    heading: str
    no_token: Entry
    api_error: Entry
    run: Callable[[GitHubClient, Reporter, RunContext], str]


COMMANDS = {
    "merge": Command(MERGE_HEADING, NO_TOKEN, API_ERROR, _run_merge),
    "publish": Command(RELEASE_HEADING, PUBLISH_NO_TOKEN, PUBLISH_API_ERROR, _run_publish),
}


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    transport: Transport | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Run the command line and return its exit code; a usage error exits through argparse.

    ``environ``, ``transport`` and ``sleep`` default to the process environment, HTTPS to ``GITHUB_API_URL`` and
    ``time.sleep``; a test passes its own. ``publish`` runs git in the current directory.
    """
    env = os.environ if environ is None else environ
    args = _build_parser().parse_args(argv)
    command = COMMANDS[args.command]
    reporter = Reporter(env, command.heading)
    if args.command == "merge":
        reporter.row("PR", f"#{args.pr}")
    try:
        token = env.get(TOKEN_VARIABLE)
        if not token:
            raise GateConfigError(command.no_token)
        endpoint = parse_api_url(env.get(API_URL_VARIABLE, DEFAULT_API_URL))
        client = GitHubClient(HttpsTransport(endpoint) if transport is None else transport, token, command.api_error)
        result = command.run(client, reporter, RunContext(args, env, sleep))
    except GateError as error:
        reporter.refuse(error)
        reporter.write_summary(RESULT_REFUSED.format(text=error.annotation_text))
        return error.exit_code
    return EXIT_OK if reporter.write_summary(result) else EXIT_CONFIG


if __name__ == "__main__":
    sys.exit(main())
