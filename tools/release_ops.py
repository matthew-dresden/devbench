#!/usr/bin/env python3
"""release_ops: the merge gate that squash-merges one pull request into main (spec 1 section 4.3).

The merge-to-main workflow runs this tool with a short-lived GitHub App token. It refuses unless
the pull request is open, not a draft, based on main, titled as a conventional commit, green on
every check the main ruleset requires plus one ``Tests (Python X.Y)`` per version its head
declares, and mergeable. It then squash-merges with the head commit pinned, sets the squash
subject to ``<PR title> (#<n>)`` and a fixed body, and reads the commit back to confirm the
subject. The ``main-merge-gate`` ruleset that leaves the release App as the only actor able to
update main is applied by the operator after the workflow merges; docs/releasing.md describes
it. Until then a person can still merge by hand.

Usage:
    python3 tools/release_ops.py merge --repo OWNER/NAME --pr N [--base BRANCH] [--run-url URL]
                                       [--dry-run] [--pyproject PATH]

Environment:
    GH_TOKEN             required; the token every request carries
    GITHUB_API_URL       optional; an https URL, default https://api.github.com
    GITHUB_ACTIONS       optional; ``true`` turns messages into workflow annotations
    GITHUB_STEP_SUMMARY  optional; a file the job summary is appended to

The steps, in order (each passed check prints ``ok <check>``):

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

Exit codes:
    0  merged, or a dry run that would merge
    1  refused before any write
    2  usage error (argparse)
    3  configuration or environment error: no GH_TOKEN, a bad GITHUB_API_URL, a rules failure, or a
       job summary that cannot be written after a run that would otherwise exit 0
    4  GitHub rejected the merge or a call failed
    5  merged, but the commit subject differs: an alarm, the commit is already on main

Every E- message goes to stderr, and under GitHub Actions also to stdout as ``::error::<id>
<message>``; ``%``, CR and LF are escaped as GitHub requires. The token is never printed: the
client replaces it with ``***`` in every error text.

Importable API: ``main``, ``GitHubClient`` and the ``Transport`` it sends through. A test passes a
fake transport and a recording ``sleep`` to ``main``, so the gate runs with no network and no waiting.
The only wait in this module is the bounded mergeability poll.
"""

from __future__ import annotations

import argparse
import base64
import functools
import http.client
import json
import os
import re
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple, Protocol
from urllib.parse import quote, urlencode, urlsplit

from conventional_title import INVALID_PREFIX as TITLE_REASON_PREFIX
from conventional_title import ConfigError, escape_annotation, load_rules, validate
from python_versions import PythonVersionsError, parse_python_versions

PROG = "release_ops.py"
DEFAULT_API_URL = "https://api.github.com"
DEFAULT_BASE = "main"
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
API_VERSION = "2022-11-28"
SHA_DISPLAY_LENGTH = 7
MASK = "***"
NO_MESSAGE = "no message in the response"

HTTP_OK = 200
HTTP_NOT_FOUND = 404
HTTP_CONFLICT = 409
HTTP_REJECTED = frozenset({405, 422})
HTTP_NO_STATUS = 0

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_CONFIG = 3
EXIT_GITHUB = 4
EXIT_POST_MERGE = 5

TOKEN_VARIABLE = "GH_TOKEN"
API_URL_VARIABLE = "GITHUB_API_URL"
ACTIONS_VARIABLE = "GITHUB_ACTIONS"
SUMMARY_VARIABLE = "GITHUB_STEP_SUMMARY"

# python_versions.PythonVersionsError text starts with this label. The gate drops it, and the label of
# the title tool, from the reasons it embeds, so a line does not carry a label twice.
PYTHON_VERSIONS_ERROR_PREFIX = "error: "

COMMIT_ID = re.compile(r"[0-9a-f]{40}")
PULL_NUMBER = re.compile(r"[1-9][0-9]*")
REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*/(?!\.{1,2}\Z)[A-Za-z0-9_.-]+")
NO_WHITESPACE_OR_CONTROL = r"[^\s\x00-\x1f\x7f-\x9f]+"
BRANCH = re.compile(NO_WHITESPACE_OR_CONTROL)
RUN_URL = re.compile(f"https://{NO_WHITESPACE_OR_CONTROL}")
# Characters that Markdown or a table would read as markup in a summary cell.
MARKDOWN_SPECIAL = re.compile(r"([\\`*_\[\]<>|~])")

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
# Messages the catalog does not number: an E-TITLE-2x config error is printed as it is, and a bad
# GITHUB_API_URL is a configuration error of this tool.
CONFIG_ERROR = Entry(None, "{message}")
BAD_API_URL = Entry(None, "config error: GITHUB_API_URL must be an https URL with a host, got {url}")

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

SUMMARY_HEADING = "### Merge to main"
SUMMARY_ERROR = "error: cannot write {variable} {path}: {reason}"


class GateError(Exception):
    """A refusal or failure of the gate; ``str(error)`` is its message and ``exit_code`` the code to exit with."""

    exit_code: int

    def __init__(self, entry: Entry, **fields: object) -> None:
        super().__init__(entry.template.format(**fields))
        self.gate_id = entry.gate_id

    @property
    def annotation_text(self) -> str:
        """``<id> <message>``, or the message alone for an error the catalog gives no id."""
        return f"{self.gate_id} {self}" if self.gate_id else str(self)


class RefusalError(GateError):
    """The gate refused before any write (exit 1)."""

    exit_code = EXIT_REFUSED


class GateConfigError(GateError):
    """A configuration or environment error (exit 3)."""

    exit_code = EXIT_CONFIG


class GitHubError(GateError):
    """GitHub rejected the merge, or a call failed or answered in an unexpected shape (exit 4)."""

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


def mask_secret(text: str, secret: str | None) -> str:
    """``text`` with every occurrence of ``secret`` replaced by ``MASK``; ``text`` unchanged when there is no secret."""
    return text.replace(secret, MASK) if secret else text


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
        """The E-GATE-14 error for this response, with ``message``."""
        return self._client.failure(self.status, self.method, self.path, message)

    def ensure_ok(self) -> ApiResponse:
        """This response when its status is 200, else raise E-GATE-14 with GitHub's message."""
        if self.status != HTTP_OK:
            raise self.fail(self.message)
        return self

    def pick(self, node: object, *keys: str, kind: type | tuple[type, ...]) -> Any:
        """Follow ``keys`` into ``node`` and return the value if it is a ``kind``, else raise E-GATE-14.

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
        """The 40-hex commit id at ``keys`` of the body, else raise E-GATE-14: it goes into request paths."""
        sha: str = self.value(*keys, kind=str)
        if COMMIT_ID.fullmatch(sha) is None:
            raise self.fail(f'unexpected response: "{".".join(keys)}" is not a commit id')
        return sha


class GitHubClient:
    """Sends requests through a transport with the token, and masks the token in every error text it builds."""

    def __init__(self, transport: Transport, token: str) -> None:
        self._transport = transport
        self._token = token

    def mask(self, text: str) -> str:
        return mask_secret(text, self._token)

    def failure(self, status: int, method: str, path: str, message: str) -> GitHubError:
        return GitHubError(API_ERROR, status=status, method=method, path=self.mask(path), message=self.mask(message))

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
        return self.request("PUT", path, json.dumps(payload, separators=(",", ":")).encode("ascii"))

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
    """

    def __init__(self, environ: Mapping[str, str]) -> None:
        self._annotate = environ.get(ACTIONS_VARIABLE) == "true"
        self._summary_path = environ.get(SUMMARY_VARIABLE) or None
        self._secret = environ.get(TOKEN_VARIABLE)
        self._rows: list[tuple[str, str]] = []

    def say(self, line: str) -> None:
        print(mask_secret(line, self._secret))

    def passed(self, check: str) -> None:
        self.say(f"ok {check}")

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
        """Record a summary row; the rows appear in the order they are recorded, before the result."""
        self._rows.append((field, value))

    def write_summary(self, result: str) -> bool:
        """Append the summary table to ``GITHUB_STEP_SUMMARY`` when it is set; False when that fails.

        A failure prints one ``error: cannot write ...`` line. What it does to the exit code is the caller's decision.
        """
        if self._summary_path is None:
            return True
        rows = [*self._rows, ("Result", result)]
        table = "".join(f"| {field} | {_cell(mask_secret(value, self._secret))} |\n" for field, value in rows)
        try:
            with Path(self._summary_path).open("a", encoding="utf-8") as summary:
                summary.write(f"{SUMMARY_HEADING}\n| Field | Value |\n|---|---|\n{table}\n")
        except OSError as exc:
            self._complain(
                SUMMARY_ERROR.format(variable=SUMMARY_VARIABLE, path=self._summary_path, reason=exc.strerror)
            )
            return False
        return True

    def _complain(self, line: str) -> None:
        print(mask_secret(line, self._secret), file=sys.stderr)


def _cell(text: str) -> str:
    """``text`` with every character Markdown would read as markup escaped, so it stays inside its table cell."""
    return MARKDOWN_SPECIAL.sub(r"\\\1", text)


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
# The command line
# ---------------------------------------------------------------------------

# --help is the Section 14.2 text at any terminal width: argparse would otherwise wrap the usage line and
# the option help to the terminal, so both are fixed here.
_MERGE_USAGE = (
    f"{PROG} merge [-h] --repo OWNER/NAME --pr N [--base BRANCH] [--run-url URL] [--dry-run] [--pyproject PATH]"
)
_HELP_WIDTH = 80
_EXIT_CODES = (
    "exit codes: 0 merged or would merge, 1 refused, 2 usage, 3 config, 4 GitHub error, 5 post-merge check failed"
)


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


def _build_parser() -> argparse.ArgumentParser:
    formatter = functools.partial(argparse.RawDescriptionHelpFormatter, width=_HELP_WIDTH)
    parser = argparse.ArgumentParser(
        prog=PROG, description="Merge gate for main. Needs GH_TOKEN.", formatter_class=formatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    merge = commands.add_parser(
        "merge",
        usage=_MERGE_USAGE,
        help="validate a PR and squash-merge it into main",
        epilog=_EXIT_CODES,
        formatter_class=formatter,
    )
    merge.add_argument(
        "--repo",
        required=True,
        type=_checked(REPOSITORY, "OWNER/NAME"),
        metavar="OWNER/NAME",
        help="repository, for example matthew-dresden/devbench",
    )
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
    merge.add_argument(
        "--pyproject",
        type=Path,
        default=DEFAULT_PYPROJECT,
        metavar="PATH",
        help=f"path to pyproject.toml (default: {DEFAULT_PYPROJECT})",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    transport: Transport | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Run the command line and return its exit code; a usage error exits through argparse.

    ``environ``, ``transport`` and ``sleep`` default to the process environment, HTTPS to ``GITHUB_API_URL`` and
    ``time.sleep``; a test passes its own.
    """
    env = os.environ if environ is None else environ
    args = _build_parser().parse_args(argv)
    reporter = Reporter(env)
    reporter.row("PR", f"#{args.pr}")
    try:
        token = env.get(TOKEN_VARIABLE)
        if not token:
            raise GateConfigError(NO_TOKEN)
        endpoint = parse_api_url(env.get(API_URL_VARIABLE, DEFAULT_API_URL))
        client = GitHubClient(HttpsTransport(endpoint) if transport is None else transport, token)
        result = MergeGate(client, reporter, sleep, args).run()
    except GateError as error:
        reporter.refuse(error)
        reporter.write_summary(RESULT_REFUSED.format(text=error.annotation_text))
        return error.exit_code
    return EXIT_OK if reporter.write_summary(result) else EXIT_CONFIG


if __name__ == "__main__":
    sys.exit(main())
