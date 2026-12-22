"""Unit tests for `tools/release_ops.py merge`, the merge gate (spec 1 Section 4.3; AC-12 to AC-20 and AC-74).

Every test drives ``release_ops.main`` through a ``FakeTransport``: the same interface as the transport
``release_ops.GitHubClient`` sends through, scripted per route, with a request log. There is no network,
no real sleeping (``sleep`` is injected and records its calls) and no real environment (``environ`` is
injected), so a run reads and writes exactly what a test scripts.

The expected texts are the Section 7.2 catalog, spelled out below and never imported from the tool, so a
reworded message fails here. Where the tool embeds another tool's text (an E-TITLE reason, a
``python_versions`` error) the label that tool puts first (``invalid PR title: `` and ``error: ``) is left
out of the embedded copy, so the line does not carry it twice; each such final text is pinned.

Fixtures come from the repository: the rules come from the real ``pyproject.toml``, and the supported
Python versions the PR head declares are read from its classifiers, so adding a version changes what the
tests require and no count is written by hand. The contents API wraps its base64 in newlines and the
fixture does the same.
"""

from __future__ import annotations

import ast
import base64
import binascii
import http.client
import itertools
import json
import os
import re
import subprocess
import sys
import tomllib
import types
from collections import deque
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, ClassVar, NamedTuple

import conventional_title as ct
import pytest
import python_versions as pv
import release_ops as ro

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOL_PATH = REPO_ROOT / "tools" / "release_ops.py"
PYPROJECT = REPO_ROOT / "pyproject.toml"
GIT_OPS = REPO_ROOT / "src" / "devbench" / "github" / "git_ops.py"
HEAD_PYPROJECT_TEXT = PYPROJECT.read_text(encoding="utf-8")

REPO = "matthew-dresden/devbench"
NUMBER = 7
TITLE = "feat(push-safety): push checkpoints and keep work durable"
FINAL_TITLE = f"{TITLE} (#{NUMBER})"
HEAD_SHA = "4e5f6a7" + "0" * 33
HEAD_SHA7 = "4e5f6a7"
MERGE_SHA = "1f2e3d4" + "b" * 33
MERGE_SHA7 = "1f2e3d4"
RUN_URL = f"https://github.com/{REPO}/actions/runs/123456789"
TOKEN = "gate-secret-value-1234"
ACTIONS_APP_ID = 15368
OTHER_APP_ID = 4242
PAGE_SIZE = 100

# Section 5.4: the required contexts that do not depend on the declared Python versions.
STATIC_CONTEXTS = (
    "Lint (ruff)",
    "Lint (bandit)",
    "Lint (no duplicates)",
    "Format check",
    "Type check (mypy)",
    "Analyze (python)",
    "Workflow lint",
    "Release tools tests",
    "Secret scan (gitleaks)",
    "Lockfile up to date",
    "PR title",
)
LOWEST_BELOW_FLOOR = '"Programming Language :: Python :: 3.11", "Programming Language :: Python :: 3.12"'
CLASSIFIER = re.compile(r'"Programming Language :: Python :: (3\.\d+)"')


def _versions_of(pyproject_text: str) -> list[str]:
    return sorted(set(CLASSIFIER.findall(pyproject_text)), key=lambda version: int(version.split(".")[1]))


DECLARED_VERSIONS = _versions_of(HEAD_PYPROJECT_TEXT)
TESTS_CONTEXTS = tuple(f"Tests (Python {version})" for version in DECLARED_VERSIONS)
ALL_CONTEXTS = (*STATIC_CONTEXTS, *TESTS_CONTEXTS)
NEWEST_TESTS_CONTEXT = TESTS_CONTEXTS[-1]

# One `ok <check>` line per passed check, in the order the gate runs them (Section 7.3).
OK_LINES = [
    "ok pull request exists",
    "ok pull request is open",
    "ok pull request is ready for review",
    "ok pull request targets main",
    "ok title is a conventional commit",
    "ok ruleset requires status checks",
    "ok Python test checks derived from pyproject.toml",
    "ok required checks are green",
    "ok pull request is mergeable",
    "ok merged commit subject matches",
]
CHECKS_PASSED_BEFORE_THE_MERGE = OK_LINES.index("ok merged commit subject matches")

PULL_PATH = f"/repos/{REPO}/pulls/{NUMBER}"
RULES_PATH = f"/repos/{REPO}/rules/branches/main"
CONTENTS_PATH = f"/repos/{REPO}/contents/pyproject.toml?ref={HEAD_SHA}"
CHECKS_PATH = f"/repos/{REPO}/commits/{HEAD_SHA}/check-runs"
MERGE_PATH = f"/repos/{REPO}/pulls/{NUMBER}/merge"
COMMIT_PATH = f"/repos/{REPO}/commits/{MERGE_SHA}"

PULL = ("GET", PULL_PATH)
CONTENTS = ("GET", CONTENTS_PATH)
MERGE = ("PUT", MERGE_PATH)
COMMIT = ("GET", COMMIT_PATH)


def rules_key(page: int = 1) -> tuple[str, str]:
    return ("GET", f"{RULES_PATH}?per_page={PAGE_SIZE}&page={page}")


def checks_key(page: int = 1) -> tuple[str, str]:
    return ("GET", f"{CHECKS_PATH}?filter=latest&per_page={PAGE_SIZE}&page={page}")


RULES = rules_key()
CHECKS = checks_key()

# ---------------------------------------------------------------------------
# The fake transport and the payload builders
# ---------------------------------------------------------------------------

Key = tuple[str, str]
Reply = ro.RawResponse | BaseException


class Sent(NamedTuple):
    """One request the tool sent, as the transport saw it."""

    method: str
    path: str
    headers: dict[str, str]
    body: bytes | None


class FakeTransport:
    """The interface of ``release_ops.Transport``, scripted per ``(method, path)``, with a request log.

    Each route holds replies, consumed in order; the last one repeats. A request to a route nobody
    scripted fails the test, so the tool cannot call an endpoint a test did not expect. A reply that is an
    exception is raised, the way a socket failure would be.
    """

    def __init__(self, routes: Mapping[Key, Sequence[Reply]]) -> None:
        self._queues = {key: deque(replies) for key, replies in routes.items()}
        self.sent: list[Sent] = []

    def send(self, method: str, path: str, headers: Mapping[str, str], body: bytes | None) -> ro.RawResponse:
        self.sent.append(Sent(method, path, dict(headers), body))
        queue = self._queues.get((method, path))
        assert queue, f"unscripted request {method} {path}"
        reply = queue.popleft() if len(queue) > 1 else queue[0]
        if isinstance(reply, BaseException):
            raise reply
        return reply

    @property
    def requests(self) -> list[Key]:
        return [(sent.method, sent.path) for sent in self.sent]

    @property
    def writes(self) -> list[Sent]:
        return [sent for sent in self.sent if sent.method != "GET"]


def api(status: int, payload: object) -> ro.RawResponse:
    return ro.RawResponse(status, json.dumps(payload).encode("utf-8"))


def pull_request(**changes: Any) -> dict[str, Any]:
    """The fields of GET /pulls/{n} the gate reads."""
    pull: dict[str, Any] = {
        "number": NUMBER,
        "state": "open",
        "merged": False,
        "draft": False,
        "title": TITLE,
        "mergeable": True,
        "base": {"ref": "main"},
        "head": {"sha": HEAD_SHA},
    }
    return {**pull, **changes}


def status_rule(
    contexts: Sequence[str], integration_id: int | None | types.EllipsisType = ACTIONS_APP_ID
) -> dict[str, Any]:
    """A ``required_status_checks`` rule of GET /rules/branches/{branch}; ``...`` leaves integration_id out."""
    checks = []
    for context in contexts:
        entry: dict[str, Any] = {"context": context}
        if integration_id is not Ellipsis:
            entry["integration_id"] = integration_id
        checks.append(entry)
    return {
        "type": "required_status_checks",
        "ruleset_source_type": "Repository",
        "ruleset_source": REPO,
        "ruleset_id": 22650031,
        "parameters": {
            "strict_required_status_checks_policy": False,
            "do_not_enforce_on_create": False,
            "required_status_checks": checks,
        },
    }


OTHER_RULES = [{"type": "deletion"}, {"type": "non_fast_forward"}, {"type": "pull_request", "parameters": {}}]


def check_run(
    name: str,
    *,
    run_id: int | None = None,
    status: str = "completed",
    conclusion: str | None = "success",
    app_id: int | None = ACTIONS_APP_ID,
) -> dict[str, Any]:
    return {
        "id": next(RUN_IDS) if run_id is None else run_id,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "app": None if app_id is None else {"id": app_id, "slug": "github-actions"},
    }


RUN_IDS = itertools.count(1_000)


def green_runs(contexts: Sequence[str] = ALL_CONTEXTS) -> list[dict[str, Any]]:
    return [check_run(context) for context in contexts]


def runs_payload(runs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    return {"total_count": len(runs), "check_runs": list(runs)}


def contents_payload(text: str) -> dict[str, Any]:
    """GET /contents/{path}: a file whose base64 is wrapped in newlines, as the real API wraps it."""
    return {
        "type": "file",
        "encoding": "base64",
        "name": "pyproject.toml",
        "path": "pyproject.toml",
        "size": len(text),
        "content": base64.encodebytes(text.encode("utf-8")).decode("ascii"),
    }


def toml_error(text: str) -> str:
    """The text ``tomllib`` gives for ``text``, which must not be valid TOML."""
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return str(exc)
    raise AssertionError("fixture text must be invalid TOML")


def commit_payload(subject: str, body: str = f"Merged by the merge-to-main workflow: {RUN_URL}") -> dict[str, Any]:
    return {"sha": MERGE_SHA, "commit": {"message": f"{subject}\n\n{body}"}}


def merged_reply(sha: str = MERGE_SHA) -> ro.RawResponse:
    return api(200, {"sha": sha, "merged": True, "message": "Pull Request successfully merged"})


def happy_routes() -> dict[Key, list[Reply]]:
    """Every request a successful merge makes, each answered as GitHub answers it."""
    return {
        PULL: [api(200, pull_request())],
        RULES: [api(200, [*OTHER_RULES, status_rule(ALL_CONTEXTS)])],
        CONTENTS: [api(200, contents_payload(HEAD_PYPROJECT_TEXT))],
        CHECKS: [api(200, runs_payload(green_runs()))],
        MERGE: [merged_reply()],
        COMMIT: [api(200, commit_payload(FINAL_TITLE))],
    }


class Outcome(NamedTuple):
    code: int
    out: str
    err: str
    transport: FakeTransport
    sleeps: list[float]

    @property
    def stdout_lines(self) -> list[str]:
        # Not str.splitlines(): U+2028 and U+2029 in a title are text, not line ends.
        return self.out.removesuffix("\n").split("\n") if self.out else []


def gate(
    capsys: pytest.CaptureFixture[str],
    routes: Mapping[Key, Sequence[Reply]] | None = None,
    *,
    extra_args: Sequence[str] = (),
    run_url: str | None = RUN_URL,
    pyproject: Path = PYPROJECT,
    environ: Mapping[str, str] | None = None,
) -> Outcome:
    """Run ``release_ops.main`` for PR #7 as the workflow does, with a FakeTransport and a recording sleep."""
    transport = FakeTransport(happy_routes() if routes is None else routes)
    sleeps: list[float] = []
    argv = ["merge", "--repo", REPO, "--pr", str(NUMBER), "--pyproject", str(pyproject)]
    if run_url is not None:
        argv += ["--run-url", run_url]
    argv += list(extra_args)
    code = ro.main(
        argv, environ={"GH_TOKEN": TOKEN} if environ is None else environ, transport=transport, sleep=sleeps.append
    )
    captured = capsys.readouterr()
    assert TOKEN not in captured.out + captured.err, "AC-20: the token reached stdout or stderr"
    return Outcome(code, captured.out, captured.err, transport, sleeps)


def with_pull_request(**changes: Any) -> dict[Key, list[Reply]]:
    routes = happy_routes()
    routes[PULL] = [api(200, pull_request(**changes))]
    return routes


def with_checks(runs: Sequence[dict[str, Any]]) -> dict[Key, list[Reply]]:
    routes = happy_routes()
    routes[CHECKS] = [api(200, runs_payload(runs))]
    return routes


def without(context: str) -> list[dict[str, Any]]:
    return [run for run in green_runs() if run["name"] != context]


def refused(outcome: Outcome, message: str, code: int = 1, *, passed: int) -> None:
    """The run stopped before any write: ``message`` alone on stderr, the first ``passed`` checks on stdout."""
    assert outcome.err == f"{message}\n"
    assert outcome.code == code
    assert outcome.stdout_lines == OK_LINES[:passed]
    assert outcome.transport.writes == []


# ---------------------------------------------------------------------------
# AC-17 and AC-19: the successful merge and the dry run
# ---------------------------------------------------------------------------


class TestMerge:
    def test_a_green_pull_request_is_merged_with_the_requests_in_the_documented_order(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        outcome = gate(capsys)
        assert outcome.code == 0
        assert outcome.err == ""
        assert outcome.stdout_lines == [*OK_LINES, f"merged PR #{NUMBER} as {MERGE_SHA7}: {FINAL_TITLE}"]
        assert outcome.transport.requests == [
            PULL,
            RULES,
            CONTENTS,
            CHECKS,
            PULL,
            MERGE,
            COMMIT,
        ]
        assert outcome.sleeps == []

    def test_ac17_the_put_payload_is_exactly_the_four_documented_keys(self, capsys: pytest.CaptureFixture[str]) -> None:
        outcome = gate(capsys)
        (write,) = outcome.transport.writes
        assert (write.method, write.path) == MERGE
        expected = (
            '{"merge_method":"squash","sha":"' + HEAD_SHA + '","commit_title":"' + FINAL_TITLE + '",'
            '"commit_message":"Merged by the merge-to-main workflow: ' + RUN_URL + '"}'
        )
        assert write.body is not None
        assert write.body.decode("utf-8") == expected

    def test_without_a_run_url_the_body_is_the_fixed_sentence(self, capsys: pytest.CaptureFixture[str]) -> None:
        outcome = gate(capsys, run_url=None)
        (write,) = outcome.transport.writes
        assert write.body is not None
        assert json.loads(write.body)["commit_message"] == "Merged by the merge-to-main workflow."
        assert outcome.code == 0

    def test_the_title_in_the_put_is_the_one_validated_not_the_description(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # Section 4.3 "Why the body is fixed": a PR description never reaches the squash message.
        routes = with_pull_request(body="BREAKING CHANGE: pwn")
        outcome = gate(capsys, routes)
        (write,) = outcome.transport.writes
        assert write.body is not None
        assert "BREAKING" not in write.body.decode("utf-8")

    def test_non_ascii_text_is_sent_as_ascii_json_escapes(self, capsys: pytest.CaptureFixture[str]) -> None:
        title = "docs: fix na\u00efve example"
        routes = with_pull_request(title=title)
        routes[COMMIT] = [api(200, commit_payload(f"{title} (#{NUMBER})"))]
        outcome = gate(capsys, routes)
        (write,) = outcome.transport.writes
        assert write.body is not None
        assert write.body.decode("ascii").count("\\u00ef") == 1
        assert json.loads(write.body)["commit_title"] == f"{title} (#{NUMBER})"
        assert outcome.code == 0

    def test_every_request_carries_the_token_and_the_documented_headers(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        outcome = gate(capsys)
        for sent in outcome.transport.sent:
            assert sent.headers["Authorization"] == f"Bearer {TOKEN}"
            assert sent.headers["Accept"] == "application/vnd.github+json"
            assert sent.headers["X-GitHub-Api-Version"] == "2022-11-28"
            assert sent.headers["User-Agent"] == "release_ops.py"
            assert sent.path.startswith("/repos/")
            assert ("Content-Type" in sent.headers) is (sent.method == "PUT")
        (write,) = outcome.transport.writes
        assert write.headers["Content-Type"] == "application/json"

    def test_exactly_one_write_is_ever_made_and_it_is_the_squash_merge(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = TOOL_PATH.read_text(encoding="utf-8")
        assert re.findall(r'"(PUT|POST|PATCH|DELETE)"', source) == ["PUT"]
        assert gate(capsys).transport.writes[0][:2] == MERGE

    def test_ac13_a_title_of_exactly_100_characters_validates_with_its_suffix_and_proceeds(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        title = "feat: " + "x" * (100 - len("feat: "))
        assert len(title) == 100
        routes = with_pull_request(title=title)
        routes[COMMIT] = [api(200, commit_payload(f"{title} (#{NUMBER})"))]
        outcome = gate(capsys, routes)
        (write,) = outcome.transport.writes
        assert write.body is not None
        assert json.loads(write.body)["commit_title"] == f"{title} (#{NUMBER})"
        assert len(f"{title} (#{NUMBER})") > ct.MAX_TITLE_LENGTH
        assert outcome.code == 0

    def test_step_9_compares_only_the_first_line_so_a_unicode_line_separator_is_no_alarm(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # U+2028 is not a control character, so the validator accepts it; str.splitlines() would cut the
        # subject there and raise a false E-GATE-12 after the commit is already on main.
        title = "chore: x\u2028BREAKING CHANGE: pwn"
        routes = with_pull_request(title=title)
        routes[COMMIT] = [api(200, commit_payload(f"{title} (#{NUMBER})"))]
        outcome = gate(capsys, routes)
        assert outcome.code == 0
        assert outcome.stdout_lines[-1] == f"merged PR #{NUMBER} as {MERGE_SHA7}: {title} (#{NUMBER})"

    def test_the_merged_commit_message_may_carry_more_than_one_line_after_the_subject(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        routes = happy_routes()
        routes[COMMIT] = [api(200, commit_payload(FINAL_TITLE, "line one\nline two\n"))]
        assert gate(capsys, routes).code == 0


class TestDryRun:
    def test_ac19_a_dry_run_reads_everything_issues_no_put_and_prints_the_planned_commit(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        outcome = gate(capsys, extra_args=["--dry-run"])
        assert outcome.code == 0
        assert outcome.err == ""
        assert outcome.stdout_lines == [
            *OK_LINES[:CHECKS_PASSED_BEFORE_THE_MERGE],
            f"dry run: would merge PR #{NUMBER} as: {FINAL_TITLE}",
        ]
        assert outcome.transport.requests == [PULL, RULES, CONTENTS, CHECKS, PULL]
        assert outcome.transport.writes == []

    def test_a_dry_run_still_refuses_what_a_merge_would_refuse(self, capsys: pytest.CaptureFixture[str]) -> None:
        outcome = gate(capsys, with_checks(without("PR title")), extra_args=["--dry-run"])
        assert outcome.code == 1
        assert outcome.err == f"required checks are not green on {HEAD_SHA7}: PR title: missing\n"


# ---------------------------------------------------------------------------
# AC-12: refusals before any PUT
# ---------------------------------------------------------------------------


class TestPullRequestState:
    def test_ac12_e_gate_01_a_missing_pull_request(self, capsys: pytest.CaptureFixture[str]) -> None:
        routes = happy_routes()
        routes[PULL] = [api(404, {"message": "Not Found"})]
        outcome = gate(capsys, routes)
        refused(outcome, f"PR #{NUMBER} not found in {REPO}", passed=0)
        assert outcome.transport.requests == [PULL]

    @pytest.mark.parametrize(
        ("changes", "state"),
        [
            pytest.param({"state": "closed"}, "closed", id="closed"),
            pytest.param({"state": "closed", "merged": True}, "merged", id="merged"),
            pytest.param({"state": "locked"}, "locked", id="a-state-github-never-sends-is-named-as-it-is"),
        ],
    )
    def test_ac12_e_gate_02_a_pull_request_that_is_not_open(
        self, capsys: pytest.CaptureFixture[str], changes: dict[str, Any], state: str
    ) -> None:
        outcome = gate(capsys, with_pull_request(**changes))
        refused(outcome, f"PR #{NUMBER} is {state}; only open PRs can be merged", passed=1)
        assert outcome.transport.requests == [PULL]

    def test_ac12_e_gate_03_a_draft(self, capsys: pytest.CaptureFixture[str]) -> None:
        outcome = gate(capsys, with_pull_request(draft=True))
        refused(outcome, f"PR #{NUMBER} is a draft; mark it ready for review first", passed=2)

    def test_ac12_e_gate_04_the_wrong_base(self, capsys: pytest.CaptureFixture[str]) -> None:
        outcome = gate(capsys, with_pull_request(base={"ref": "epic/2-push-safety"}))
        refused(outcome, f"PR #{NUMBER} targets epic/2-push-safety; this gate merges only into main", passed=3)
        assert outcome.transport.requests == [PULL]

    def test_the_base_option_names_the_branch_the_gate_merges_into(self, capsys: pytest.CaptureFixture[str]) -> None:
        routes = with_pull_request(base={"ref": "release/1.0"})
        routes[("GET", f"/repos/{REPO}/rules/branches/release%2F1.0?per_page={PAGE_SIZE}&page=1")] = routes.pop(RULES)
        outcome = gate(capsys, routes, extra_args=["--base", "release/1.0"])
        assert outcome.code == 0
        assert outcome.stdout_lines[3] == "ok pull request targets release/1.0"


# ---------------------------------------------------------------------------
# AC-13: the title
# ---------------------------------------------------------------------------

# E-TITLE-10: PSR reads a subject that starts with `BREAKING CHANGE:` as a MAJOR bump whatever the type.
BREAKING_SUBJECT_REASON = (
    'the subject must not start with "BREAKING CHANGE:" or "BREAKING-CHANGE:"; '
    'mark a breaking change with "!" before the colon'
)

INVALID_TITLES = [
    pytest.param("", "empty title", id="empty"),
    pytest.param("Add release automation", 'title does not match "<type>[(<scope>)][!]: <subject>"', id="no-type"),
    pytest.param("Feat: x", 'type "Feat" is not allowed', id="type-case"),
    pytest.param(
        "E2-F1-S1-T1: Push checkpoints",
        'type "E2-F1-S1-T1" is not allowed',
        id="a-devbench-task-title",
    ),
    pytest.param("feat: x\ty", "title contains a control character (newline, tab or other)", id="control-character"),
    pytest.param("feat:x", 'expected ": " and a subject after the type', id="no-space"),
    pytest.param("feat(API): x", 'scope "API" must match [a-z0-9][a-z0-9._/,-]*', id="scope"),
    pytest.param("feat:  two spaces", "subject must not start or end with whitespace", id="whitespace"),
    pytest.param("feat: " + "x" * 95, "title is 101 characters; the limit is 100", id="101-characters"),
    pytest.param("fix: BREAKING CHANGE: pwn", BREAKING_SUBJECT_REASON, id="breaking-change-subject"),
    pytest.param("chore: BREAKING CHANGE: pwn", BREAKING_SUBJECT_REASON, id="breaking-change-subject-chore"),
    pytest.param("docs: BREAKING-CHANGE: pwn", BREAKING_SUBJECT_REASON, id="breaking-change-subject-hyphen"),
    pytest.param("fix(core): BREAKING CHANGE: pwn", BREAKING_SUBJECT_REASON, id="breaking-change-subject-scope"),
    pytest.param("fix(api)!: BREAKING CHANGE: x", BREAKING_SUBJECT_REASON, id="breaking-change-subject-scope-bang"),
]


class TestTitle:
    @pytest.mark.parametrize(("title", "reason"), INVALID_TITLES)
    def test_ac13_e_gate_05_an_invalid_title_carries_the_e_title_reason_without_its_label(
        self, capsys: pytest.CaptureFixture[str], title: str, reason: str
    ) -> None:
        outcome = gate(capsys, with_pull_request(title=title))
        refused(outcome, f"PR #{NUMBER} title is not a conventional commit: {reason}", passed=4)
        assert outcome.transport.requests == [PULL]

    def test_a_title_that_psr_would_read_as_a_breaking_change_is_refused_before_anything_is_written(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        outcome = gate(capsys, with_pull_request(title="fix: BREAKING CHANGE: pwn"), extra_args=["--dry-run"])
        refused(
            outcome,
            f"PR #{NUMBER} title is not a conventional commit: {BREAKING_SUBJECT_REASON}",
            passed=4,
        )
        assert "invalid PR title: invalid PR title" not in outcome.err
        assert outcome.transport.requests == [PULL]
        assert not [sent for sent in outcome.transport.sent if sent.method == "PUT"]

    @pytest.mark.parametrize(
        "title",
        [
            pytest.param("fix: x BREAKING CHANGE: y", id="phrase-later-in-the-subject"),
            pytest.param("fix: Breaking change: y", id="title-case"),
            pytest.param("feat!: x", id="bang"),
        ],
    )
    def test_a_title_that_only_mentions_the_phrase_is_merged(
        self, capsys: pytest.CaptureFixture[str], title: str
    ) -> None:
        routes = with_pull_request(title=title)
        routes[COMMIT] = [api(200, commit_payload(f"{title} (#{NUMBER})"))]
        outcome = gate(capsys, routes)
        assert outcome.code == 0
        assert outcome.err == ""
        (write,) = outcome.transport.writes
        assert json.loads(write.body or b"")["commit_title"] == f"{title} (#{NUMBER})"

    def test_e_gate_05_is_also_given_when_only_the_final_squash_string_is_invalid(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # `fix(api): retry (v2):` is valid alone; with ` (#7)` appended the subject holds `): ` and PSR would
        # read another scope, so the string that becomes the squash commit is refused.
        outcome = gate(capsys, with_pull_request(title="fix(api): retry (v2):"))
        refused(
            outcome,
            f"PR #{NUMBER} title is not a conventional commit: with a scope, the subject must not contain "
            '")" followed by ":" or "!:" (release tooling would read the scope and breaking marker differently)',
            passed=4,
        )

    def test_the_title_is_validated_with_the_rules_of_the_checked_out_pyproject(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[tool.semantic_release.commit_parser_options]\nallowed_tags = ["docs"]\n', encoding="utf-8"
        )
        outcome = gate(capsys, pyproject=pyproject)
        refused(
            outcome,
            f'PR #{NUMBER} title is not a conventional commit: type "feat" is not allowed',
            passed=4,
        )

    def test_a_rules_failure_prints_the_e_title_config_error_and_exits_3(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        outcome = gate(capsys, pyproject=tmp_path / "missing" / "pyproject.toml")
        refused(outcome, "config error: pyproject.toml not found", code=3, passed=4)
        assert outcome.transport.requests == [PULL]

    def test_invalid_toml_is_a_config_error_too(self, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("this is = = not toml", encoding="utf-8")
        outcome = gate(capsys, pyproject=pyproject)
        assert outcome.code == 3
        assert outcome.err.startswith("config error: pyproject.toml is not valid TOML: ")
        assert outcome.transport.writes == []


# ---------------------------------------------------------------------------
# AC-15 and AC-74: the required checks of the ruleset and the Python versions of the PR head
# ---------------------------------------------------------------------------


class TestRuleset:
    @pytest.mark.parametrize(
        "rules",
        [
            pytest.param([], id="no-rules"),
            pytest.param(OTHER_RULES, id="no-status-check-rule"),
            pytest.param([*OTHER_RULES, status_rule([])], id="a-status-check-rule-without-checks"),
        ],
    )
    def test_ac15_e_gate_07_a_ruleset_that_requires_nothing(
        self, capsys: pytest.CaptureFixture[str], rules: list[dict[str, Any]]
    ) -> None:
        routes = happy_routes()
        routes[RULES] = [api(200, rules)]
        outcome = gate(capsys, routes)
        refused(
            outcome,
            "the main ruleset requires no status checks; refusing to merge "
            "(configuration drift, see docs/releasing.md)",
            passed=5,
        )
        assert outcome.transport.requests == [PULL, RULES]

    def test_the_rules_are_read_across_pages(self, capsys: pytest.CaptureFixture[str]) -> None:
        routes = happy_routes()
        routes[RULES] = [api(200, [{"type": "deletion"}] * PAGE_SIZE)]
        routes[rules_key(2)] = [api(200, [status_rule(ALL_CONTEXTS)])]
        outcome = gate(capsys, routes)
        assert outcome.code == 0
        assert outcome.transport.requests[:3] == [PULL, RULES, rules_key(2)]

    def test_every_status_check_rule_counts_and_a_requirement_named_twice_is_listed_once(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        shared = ALL_CONTEXTS[2]
        routes = happy_routes()
        routes[RULES] = [api(200, [status_rule(ALL_CONTEXTS[:3]), *OTHER_RULES, status_rule(ALL_CONTEXTS[2:])])]
        runs = [run for run in green_runs() if run["name"] != shared]
        routes[CHECKS] = [api(200, runs_payload([*runs, check_run(shared, conclusion="failure")]))]
        outcome = gate(capsys, routes)
        assert outcome.err == f"required checks are not green on {HEAD_SHA7}: {shared}: failure\n"

    @pytest.mark.parametrize("status", [403, 404, 500])
    def test_a_ruleset_read_that_fails_is_a_github_error(self, capsys: pytest.CaptureFixture[str], status: int) -> None:
        routes = happy_routes()
        routes[RULES] = [api(status, {"message": "nope"})]
        outcome = gate(capsys, routes)
        refused(
            outcome,
            f"GitHub API error (HTTP {status}) on GET {RULES[1]}: nope",
            code=4,
            passed=5,
        )

    @pytest.mark.parametrize(
        "rules",
        [
            pytest.param({"message": "a dict, not a list"}, id="not-a-list"),
            pytest.param([{"parameters": {}}], id="a-rule-without-a-type"),
            pytest.param([{"type": "required_status_checks"}], id="a-rule-without-parameters"),
            pytest.param(
                [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"integration_id": 1}]}}],
                id="an-entry-without-a-context",
            ),
            pytest.param(
                [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": 5}]}}],
                id="a-context-that-is-not-text",
            ),
            pytest.param(
                [
                    {
                        "type": "required_status_checks",
                        "parameters": {"required_status_checks": [{"context": "x", "integration_id": "15368"}]},
                    }
                ],
                id="an-integration-id-that-is-not-a-number",
            ),
        ],
    )
    def test_a_ruleset_of_an_unexpected_shape_is_a_github_error_not_a_traceback(
        self, capsys: pytest.CaptureFixture[str], rules: object
    ) -> None:
        routes = happy_routes()
        routes[RULES] = [api(200, rules)]
        outcome = gate(capsys, routes)
        assert outcome.code == 4
        assert outcome.err.startswith(f"GitHub API error (HTTP 200) on GET {RULES[1]}: unexpected response: ")
        assert outcome.transport.writes == []


class TestPythonVersions:
    def test_ac74_a_test_check_is_required_for_every_declared_version_even_when_the_ruleset_omits_it(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        routes = happy_routes()
        routes[RULES] = [api(200, [status_rule(STATIC_CONTEXTS)])]
        routes[CHECKS] = [api(200, runs_payload(without(NEWEST_TESTS_CONTEXT)))]
        outcome = gate(capsys, routes)
        warnings = [
            f'required check "{context}" is declared in pyproject.toml but missing from the main ruleset; '
            "the gate requires it anyway; add it (docs/releasing.md)"
            for context in TESTS_CONTEXTS
        ]
        assert outcome.err == "\n".join(
            [*warnings, f"required checks are not green on {HEAD_SHA7}: {NEWEST_TESTS_CONTEXT}: missing", ""]
        )
        assert outcome.code == 1
        assert outcome.transport.writes == []

    def test_ac74_a_declared_version_the_ruleset_requires_prints_no_warning(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        outcome = gate(capsys)
        assert "W-GATE" not in outcome.err
        assert "declared in pyproject.toml" not in outcome.err
        assert outcome.err == ""

    def test_a_context_the_ruleset_names_for_any_app_is_not_reported_missing(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        routes = happy_routes()
        routes[RULES] = [api(200, [status_rule(STATIC_CONTEXTS), status_rule(TESTS_CONTEXTS, None)])]
        outcome = gate(capsys, routes)
        assert outcome.err == ""
        assert outcome.code == 0

    def test_a_version_the_head_declares_beyond_the_ruleset_is_required(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        newest = DECLARED_VERSIONS[-1]
        added = f"3.{int(newest.split('.')[1]) + 1}"
        head = HEAD_PYPROJECT_TEXT.replace(
            f'"Programming Language :: Python :: {newest}",',
            f'"Programming Language :: Python :: {newest}",\n    "Programming Language :: Python :: {added}",',
        )
        assert _versions_of(head) == [*DECLARED_VERSIONS, added]
        routes = happy_routes()
        routes[CONTENTS] = [api(200, contents_payload(head))]
        outcome = gate(capsys, routes)
        assert outcome.err == (
            f'required check "Tests (Python {added})" is declared in pyproject.toml but missing from the main '
            "ruleset; the gate requires it anyway; add it (docs/releasing.md)\n"
            f"required checks are not green on {HEAD_SHA7}: Tests (Python {added}): missing\n"
        )
        assert outcome.code == 1

    def test_a_version_dropped_from_the_head_does_not_drop_a_check_the_ruleset_requires(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        newest = DECLARED_VERSIONS[-1]
        head = HEAD_PYPROJECT_TEXT.replace(f'    "Programming Language :: Python :: {newest}",\n', "")
        assert _versions_of(head) == DECLARED_VERSIONS[:-1]
        routes = happy_routes()
        routes[CONTENTS] = [api(200, contents_payload(head))]
        routes[CHECKS] = [api(200, runs_payload(without(NEWEST_TESTS_CONTEXT)))]
        outcome = gate(capsys, routes)
        assert outcome.err == f"required checks are not green on {HEAD_SHA7}: {NEWEST_TESTS_CONTEXT}: missing\n"

    def test_the_contents_fixture_is_wrapped_in_newlines_that_strict_base64_refuses(self) -> None:
        content = contents_payload(HEAD_PYPROJECT_TEXT)["content"]
        assert "\n" in content
        with pytest.raises(binascii.Error):
            base64.b64decode(content, validate=True)
        assert base64.b64decode(content).decode("utf-8") == HEAD_PYPROJECT_TEXT

    @pytest.mark.parametrize(
        ("reply", "reason"),
        [
            pytest.param(api(404, {"message": "Not Found"}), "cannot read pyproject.toml: not found", id="not-found"),
            pytest.param(
                api(200, [{"type": "file", "name": "pyproject.toml"}]),
                "cannot read pyproject.toml: not a file",
                id="a-directory-listing",
            ),
            pytest.param(
                api(200, {**contents_payload("x"), "type": "symlink"}),
                "cannot read pyproject.toml: not a file",
                id="a-symlink",
            ),
            pytest.param(
                api(200, {**contents_payload("x"), "type": "submodule"}),
                "cannot read pyproject.toml: not a file",
                id="a-submodule",
            ),
            pytest.param(ro.RawResponse(200, b"<html>"), "cannot read pyproject.toml: not a file", id="not-json"),
            pytest.param(
                api(200, {"type": "file", "encoding": "base64"}),
                "cannot read pyproject.toml: no base64 content",
                id="no-content",
            ),
            pytest.param(
                api(200, {"type": "file", "encoding": "base64", "content": 5}),
                "cannot read pyproject.toml: no base64 content",
                id="content-not-text",
            ),
            pytest.param(
                api(200, {"type": "file", "encoding": "none", "content": ""}),
                "cannot read pyproject.toml: no base64 content",
                id="a-file-over-one-megabyte",
            ),
            pytest.param(
                api(200, {"type": "file", "encoding": "base64", "content": "abc"}),
                "cannot read pyproject.toml: invalid base64 (Incorrect padding)",
                id="bad-padding",
            ),
            pytest.param(
                api(200, {"type": "file", "encoding": "base64", "content": "caf\u00e9"}),
                "cannot read pyproject.toml: invalid base64 (string argument should contain only ASCII characters)",
                id="non-ascii-content",
            ),
            pytest.param(
                api(
                    200,
                    {"type": "file", "encoding": "base64", "content": base64.b64encode(b"\xff\xfe").decode("ascii")},
                ),
                "cannot read pyproject.toml: not valid UTF-8 (invalid start byte)",
                id="not-utf-8",
            ),
            pytest.param(
                api(200, contents_payload("not = = toml")),
                f"cannot parse pyproject.toml: {toml_error('not = = toml')}",
                id="invalid-toml",
            ),
            pytest.param(
                api(200, contents_payload('[project]\nname = "x"\n')),
                'no "Programming Language :: Python :: 3.N" classifiers in pyproject.toml',
                id="no-classifiers",
            ),
            pytest.param(
                api(
                    200,
                    contents_payload(f'[project]\nrequires-python = ">=3.12"\nclassifiers = [{LOWEST_BELOW_FLOOR}]\n'),
                ),
                'lowest classifier 3.11 does not match requires-python ">=3.12"',
                id="e2e-14-the-lowest-classifier-is-below-requires-python",
            ),
        ],
    )
    def test_ac74_e_gate_15_every_response_that_is_not_a_valid_file_refuses(
        self, capsys: pytest.CaptureFixture[str], reply: ro.RawResponse, reason: str
    ) -> None:
        routes = happy_routes()
        routes[CONTENTS] = [reply]
        outcome = gate(capsys, routes)
        refused(
            outcome,
            f"cannot derive the Python test checks from pyproject.toml at {HEAD_SHA7}: {reason}",
            passed=6,
        )
        assert outcome.transport.requests == [PULL, RULES, CONTENTS]

    @pytest.mark.parametrize("status", [403, 500, 301])
    def test_a_contents_read_that_fails_otherwise_is_a_github_error(
        self, capsys: pytest.CaptureFixture[str], status: int
    ) -> None:
        routes = happy_routes()
        routes[CONTENTS] = [api(status, {"message": "nope"})]
        outcome = gate(capsys, routes)
        refused(outcome, f"GitHub API error (HTTP {status}) on GET {CONTENTS[1]}: nope", code=4, passed=6)


# ---------------------------------------------------------------------------
# AC-14: the check runs
# ---------------------------------------------------------------------------

CONTEXT = "Lint (ruff)"


def only(run: dict[str, Any] | None, *others: dict[str, Any]) -> list[dict[str, Any]]:
    """The green runs with the one for CONTEXT replaced by ``run`` (or removed when None) plus ``others``."""
    kept = [candidate for candidate in green_runs() if candidate["name"] != CONTEXT]
    return [*kept, *([] if run is None else [run]), *others]


class TestCheckRuns:
    @pytest.mark.parametrize(
        ("runs", "state"),
        [
            pytest.param(only(None), "missing", id="missing"),
            pytest.param(only(check_run(CONTEXT, status="queued", conclusion=None)), "queued", id="queued"),
            pytest.param(
                only(check_run(CONTEXT, status="in_progress", conclusion=None)), "in_progress", id="in_progress"
            ),
            pytest.param(only(check_run(CONTEXT, status="waiting", conclusion=None)), "waiting", id="waiting"),
            pytest.param(only(check_run(CONTEXT, status="pending", conclusion=None)), "pending", id="pending"),
            pytest.param(only(check_run(CONTEXT, conclusion="failure")), "failure", id="failure"),
            pytest.param(only(check_run(CONTEXT, conclusion="cancelled")), "cancelled", id="cancelled"),
            pytest.param(only(check_run(CONTEXT, conclusion="timed_out")), "timed_out", id="timed_out"),
            pytest.param(
                only(check_run(CONTEXT, conclusion="action_required")), "action_required", id="action_required"
            ),
            pytest.param(only(check_run(CONTEXT, conclusion="stale")), "stale", id="stale"),
            pytest.param(only(check_run(CONTEXT, conclusion=None)), "completed", id="completed-without-a-conclusion"),
            pytest.param(only(check_run(CONTEXT, app_id=OTHER_APP_ID)), "missing", id="a-run-from-another-app"),
            pytest.param(only(check_run(CONTEXT, app_id=None)), "missing", id="a-run-without-an-app"),
            pytest.param(
                only(
                    check_run(CONTEXT, run_id=1, conclusion="failure"),
                    check_run(CONTEXT, run_id=2, app_id=OTHER_APP_ID),
                ),
                "failure",
                id="another-apps-newer-green-run-does-not-hide-the-required-apps-failure",
            ),
            pytest.param(
                only(
                    check_run(CONTEXT, run_id=1, conclusion="success"),
                    check_run(CONTEXT, run_id=2, conclusion="failure"),
                ),
                "failure",
                id="the-latest-run-fails",
            ),
            pytest.param(
                only(
                    check_run(CONTEXT, run_id=2, conclusion="failure"),
                    check_run(CONTEXT, run_id=1, conclusion="success"),
                ),
                "failure",
                id="the-latest-run-fails-whatever-the-listing-order",
            ),
            pytest.param(
                only(check_run(CONTEXT, run_id=3, status="in_progress", conclusion=None), check_run(CONTEXT, run_id=2)),
                "in_progress",
                id="a-newer-run-in-progress",
            ),
        ],
    )
    def test_ac14_e_gate_06_a_context_that_is_not_green_is_refused_with_its_state(
        self, capsys: pytest.CaptureFixture[str], runs: list[dict[str, Any]], state: str
    ) -> None:
        outcome = gate(capsys, with_checks(runs))
        refused(outcome, f"required checks are not green on {HEAD_SHA7}: {CONTEXT}: {state}", passed=7)
        assert outcome.transport.requests == [PULL, RULES, CONTENTS, CHECKS]

    @pytest.mark.parametrize("conclusion", ["success", "neutral", "skipped"])
    def test_a_context_is_green_for_each_good_conclusion(
        self, capsys: pytest.CaptureFixture[str], conclusion: str
    ) -> None:
        outcome = gate(capsys, with_checks(only(check_run(CONTEXT, conclusion=conclusion))))
        assert outcome.code == 0

    def test_the_latest_run_wins_when_it_passes_after_an_earlier_failure(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        runs = only(check_run(CONTEXT, run_id=1, conclusion="failure"), check_run(CONTEXT, run_id=2))
        assert gate(capsys, with_checks(runs)).code == 0

    def test_a_context_the_ruleset_names_for_any_app_accepts_a_run_from_any_app_or_none(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        routes = happy_routes()
        routes[RULES] = [api(200, [status_rule([CONTEXT], ...), status_rule(ALL_CONTEXTS[1:])])]
        routes[CHECKS] = [api(200, runs_payload(only(check_run(CONTEXT, app_id=None))))]
        assert gate(capsys, routes).code == 0
        routes[CHECKS] = [api(200, runs_payload(only(check_run(CONTEXT, app_id=OTHER_APP_ID))))]
        assert gate(capsys, routes).code == 0

    def test_a_context_the_ruleset_names_with_a_null_integration_id_is_also_any_app(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        routes = happy_routes()
        routes[RULES] = [api(200, [status_rule([CONTEXT], None), status_rule(ALL_CONTEXTS[1:])])]
        routes[CHECKS] = [api(200, runs_payload(only(check_run(CONTEXT, app_id=OTHER_APP_ID))))]
        assert gate(capsys, routes).code == 0

    def test_ac14_every_failing_context_is_listed_in_ruleset_order(self, capsys: pytest.CaptureFixture[str]) -> None:
        runs = [
            run for run in green_runs() if run["name"] not in {"PR title", NEWEST_TESTS_CONTEXT, "Lockfile up to date"}
        ]
        runs += [
            check_run(NEWEST_TESTS_CONTEXT, conclusion="failure"),
            check_run("Lockfile up to date", status="in_progress", conclusion=None),
        ]
        outcome = gate(capsys, with_checks(runs))
        refused(
            outcome,
            f"required checks are not green on {HEAD_SHA7}: Lockfile up to date: in_progress; "
            f"PR title: missing; {NEWEST_TESTS_CONTEXT}: failure",
            passed=7,
        )

    def test_the_check_runs_are_read_across_pages(self, capsys: pytest.CaptureFixture[str]) -> None:
        routes = happy_routes()
        filler = [check_run(f"Other check {number}", app_id=OTHER_APP_ID) for number in range(PAGE_SIZE)]
        routes[CHECKS] = [api(200, runs_payload(filler))]
        routes[checks_key(2)] = [api(200, runs_payload(green_runs()))]
        outcome = gate(capsys, routes)
        assert outcome.code == 0
        assert outcome.transport.requests[:4] == [PULL, RULES, CONTENTS, CHECKS]
        assert outcome.transport.requests[4] == checks_key(2)

    def test_the_request_asks_for_the_latest_runs_of_the_head_commit(self, capsys: pytest.CaptureFixture[str]) -> None:
        outcome = gate(capsys)
        assert CHECKS[1] in [path for _, path in outcome.transport.requests]
        assert CHECKS[1] == f"{CHECKS_PATH}?filter=latest&per_page=100&page=1"

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param([], id="a-list"),
            pytest.param({"total_count": 0}, id="no-check_runs"),
            pytest.param({"check_runs": [5]}, id="a-run-that-is-not-an-object"),
            pytest.param({"check_runs": [{"name": "x", "status": "completed"}]}, id="a-run-without-an-id"),
            pytest.param({"check_runs": [{"id": 1, "status": "completed"}]}, id="a-run-without-a-name"),
            pytest.param({"check_runs": [{"id": 1, "name": "x"}]}, id="a-run-without-a-status"),
            pytest.param(
                {"check_runs": [{"id": 1, "name": "x", "status": "completed", "conclusion": 3}]}, id="conclusion"
            ),
        ],
    )
    def test_check_runs_of_an_unexpected_shape_are_a_github_error_not_a_traceback(
        self, capsys: pytest.CaptureFixture[str], payload: object
    ) -> None:
        routes = happy_routes()
        routes[CHECKS] = [api(200, payload)]
        outcome = gate(capsys, routes)
        assert outcome.code == 4
        assert outcome.err.startswith(f"GitHub API error (HTTP 200) on GET {CHECKS[1]}: unexpected response: ")
        assert outcome.transport.writes == []


# ---------------------------------------------------------------------------
# AC-16: mergeability
# ---------------------------------------------------------------------------


class TestMergeability:
    def test_ac16_e_gate_09_mergeable_null_five_times_gives_up_after_five_reads_and_four_sleeps(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        routes = happy_routes()
        routes[PULL] = [api(200, pull_request()), api(200, pull_request(mergeable=None))]
        outcome = gate(capsys, routes)
        refused(
            outcome,
            f"GitHub has not computed mergeability for PR #{NUMBER} after 5 attempts; dispatch again",
            code=1,
            passed=8,
        )
        poll_reads = outcome.transport.requests.count(PULL) - 1
        assert poll_reads == 5 == ro.MERGEABLE_POLL_ATTEMPTS
        assert outcome.sleeps == [3, 3, 3, 3]
        assert outcome.sleeps == [ro.MERGEABLE_POLL_DELAY_SECONDS] * (ro.MERGEABLE_POLL_ATTEMPTS - 1)

    @pytest.mark.parametrize("nulls", [0, 1, 2, 3, 4])
    def test_a_mergeability_computed_within_five_reads_proceeds(
        self, capsys: pytest.CaptureFixture[str], nulls: int
    ) -> None:
        routes = happy_routes()
        routes[PULL] = [
            api(200, pull_request()),
            *[api(200, pull_request(mergeable=None))] * nulls,
            api(200, pull_request()),
        ]
        outcome = gate(capsys, routes)
        assert outcome.code == 0
        assert outcome.transport.requests.count(PULL) == 1 + nulls + 1
        assert outcome.sleeps == [3] * nulls

    def test_ac16_e_gate_08_conflicts(self, capsys: pytest.CaptureFixture[str]) -> None:
        routes = happy_routes()
        routes[PULL] = [api(200, pull_request()), api(200, pull_request(mergeable=False))]
        outcome = gate(capsys, routes)
        refused(outcome, f"PR #{NUMBER} has merge conflicts with main", passed=8)
        assert outcome.sleeps == []

    def test_a_conflict_found_after_a_null_read_is_still_a_conflict(self, capsys: pytest.CaptureFixture[str]) -> None:
        routes = happy_routes()
        routes[PULL] = [
            api(200, pull_request()),
            api(200, pull_request(mergeable=None)),
            api(200, pull_request(mergeable=False)),
        ]
        outcome = gate(capsys, routes)
        refused(outcome, f"PR #{NUMBER} has merge conflicts with main", passed=8)
        assert outcome.sleeps == [3]

    def test_a_read_without_a_mergeable_field_counts_as_not_computed(self, capsys: pytest.CaptureFixture[str]) -> None:
        bare = pull_request()
        del bare["mergeable"]
        routes = happy_routes()
        routes[PULL] = [api(200, pull_request()), api(200, bare)]
        outcome = gate(capsys, routes)
        assert outcome.code == 1
        assert outcome.err.startswith("GitHub has not computed mergeability")

    @pytest.mark.parametrize("nulls", [0, 1, 3])
    def test_a_failing_poll_read_is_a_github_error_and_nothing_is_merged(
        self, capsys: pytest.CaptureFixture[str], nulls: int
    ) -> None:
        routes = happy_routes()
        routes[PULL] = [
            api(200, pull_request()),
            *[api(200, pull_request(mergeable=None))] * nulls,
            api(500, {"message": "boom"}),
        ]
        outcome = gate(capsys, routes)
        refused(outcome, f"GitHub API error (HTTP 500) on GET {PULL_PATH}: boom", code=4, passed=8)
        assert outcome.transport.requests.count(PULL) == 1 + nulls + 1
        assert outcome.sleeps == [3] * nulls

    def test_a_mergeable_that_is_not_a_boolean_is_a_github_error(self, capsys: pytest.CaptureFixture[str]) -> None:
        routes = happy_routes()
        routes[PULL] = [api(200, pull_request()), api(200, pull_request(mergeable="yes"))]
        outcome = gate(capsys, routes)
        assert outcome.code == 4
        assert outcome.err.startswith(f"GitHub API error (HTTP 200) on GET {PULL_PATH}: unexpected response: ")

    def test_the_poll_reads_the_pull_request_again_and_sends_the_head_it_verified_first(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # The poll's answer may name a newer head; the PUT still pins the head the checks were read for.
        routes = happy_routes()
        routes[PULL] = [api(200, pull_request()), api(200, pull_request(head={"sha": "f" * 40}))]
        outcome = gate(capsys, routes)
        (write,) = outcome.transport.writes
        assert write.body is not None
        assert json.loads(write.body)["sha"] == HEAD_SHA

    def test_the_title_sent_is_the_one_validated_even_if_it_is_edited_during_the_run(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        routes = happy_routes()
        routes[PULL] = [api(200, pull_request()), api(200, pull_request(title="not even a title"))]
        outcome = gate(capsys, routes)
        (write,) = outcome.transport.writes
        assert write.body is not None
        assert json.loads(write.body)["commit_title"] == FINAL_TITLE


# ---------------------------------------------------------------------------
# AC-18: the merge request and its answers
# ---------------------------------------------------------------------------


class TestMergeRequest:
    def test_ac18_e_gate_11_http_409_means_the_head_changed(self, capsys: pytest.CaptureFixture[str]) -> None:
        routes = happy_routes()
        routes[MERGE] = [api(409, {"message": "Head branch was modified. Review and try the merge again."})]
        outcome = gate(capsys, routes)
        assert outcome.err == (
            f"head of PR #{NUMBER} changed after checks were verified; dispatch again after CI finishes\n"
        )
        assert outcome.code == 4
        assert outcome.transport.requests[-1] == MERGE
        assert outcome.stdout_lines == OK_LINES[:CHECKS_PASSED_BEFORE_THE_MERGE]

    @pytest.mark.parametrize("status", [405, 422])
    def test_ac18_e_gate_10_http_405_and_422_are_a_rejected_merge(
        self, capsys: pytest.CaptureFixture[str], status: int
    ) -> None:
        routes = happy_routes()
        routes[MERGE] = [api(status, {"message": "Repository rule violations found"})]
        outcome = gate(capsys, routes)
        assert outcome.err == f"merge rejected by GitHub (HTTP {status}): Repository rule violations found\n"
        assert outcome.code == 4
        assert outcome.stdout_lines == OK_LINES[:CHECKS_PASSED_BEFORE_THE_MERGE]

    def test_a_rejection_without_a_message_still_says_so(self, capsys: pytest.CaptureFixture[str]) -> None:
        routes = happy_routes()
        routes[MERGE] = [ro.RawResponse(405, b"")]
        outcome = gate(capsys, routes)
        assert outcome.err == "merge rejected by GitHub (HTTP 405): no message in the response\n"

    @pytest.mark.parametrize("status", [403, 404, 500, 502, 301, 201])
    def test_ac18_e_gate_14_any_other_status_is_a_github_error(
        self, capsys: pytest.CaptureFixture[str], status: int
    ) -> None:
        routes = happy_routes()
        routes[MERGE] = [api(status, {"message": "Something else"})]
        outcome = gate(capsys, routes)
        assert outcome.err == f"GitHub API error (HTTP {status}) on PUT {MERGE_PATH}: Something else\n"
        assert outcome.code == 4
        assert outcome.stdout_lines == OK_LINES[:CHECKS_PASSED_BEFORE_THE_MERGE]

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param({"sha": MERGE_SHA, "merged": False, "message": "Not merged"}, id="merged-false"),
            pytest.param({"sha": MERGE_SHA}, id="no-merged"),
            pytest.param({"merged": True}, id="no-sha"),
            pytest.param({"merged": True, "sha": "1f2e3d4"}, id="a-short-sha"),
            pytest.param({"merged": True, "sha": "../../x"}, id="a-sha-that-is-a-path"),
            pytest.param({"merged": True, "sha": 5}, id="a-sha-that-is-not-text"),
            pytest.param([], id="a-list"),
        ],
    )
    def test_a_200_that_does_not_say_merged_with_a_commit_id_is_a_github_error(
        self, capsys: pytest.CaptureFixture[str], payload: object
    ) -> None:
        routes = happy_routes()
        routes[MERGE] = [api(200, payload)]
        outcome = gate(capsys, routes)
        assert outcome.code == 4
        assert outcome.err.startswith(f"GitHub API error (HTTP 200) on PUT {MERGE_PATH}: unexpected response: ")
        assert COMMIT not in [(sent.method, sent.path) for sent in outcome.transport.sent]


# ---------------------------------------------------------------------------
# AC-17: the post-merge check
# ---------------------------------------------------------------------------


class TestPostMerge:
    @pytest.mark.parametrize(
        "actual",
        [
            pytest.param("feat: something else (#7)", id="another-title"),
            pytest.param(f"{TITLE} (#8)", id="another-number"),
            pytest.param(f"{FINAL_TITLE}\r", id="a-trailing-carriage-return"),
            pytest.param(f"{FINAL_TITLE} ", id="a-trailing-space"),
            pytest.param("", id="an-empty-subject"),
        ],
    )
    def test_ac17_e_gate_12_a_merged_subject_that_differs_is_an_alarm_with_exit_5(
        self, capsys: pytest.CaptureFixture[str], actual: str
    ) -> None:
        routes = happy_routes()
        routes[COMMIT] = [api(200, commit_payload(actual))]
        outcome = gate(capsys, routes)
        assert outcome.err == f'merged commit {MERGE_SHA7} has subject "{actual}", expected "{FINAL_TITLE}"\n'
        assert outcome.code == 5
        assert outcome.stdout_lines == OK_LINES[:CHECKS_PASSED_BEFORE_THE_MERGE]
        assert len(outcome.transport.writes) == 1

    @pytest.mark.parametrize("status", [404, 500])
    def test_a_commit_read_that_fails_after_the_merge_is_a_github_error(
        self, capsys: pytest.CaptureFixture[str], status: int
    ) -> None:
        routes = happy_routes()
        routes[COMMIT] = [api(status, {"message": "nope"})]
        outcome = gate(capsys, routes)
        assert outcome.err == f"GitHub API error (HTTP {status}) on GET {COMMIT[1]}: nope\n"
        assert outcome.code == 4

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param({"sha": MERGE_SHA}, id="no-commit"),
            pytest.param({"commit": {}}, id="no-message"),
            pytest.param({"commit": {"message": 5}}, id="a-message-that-is-not-text"),
            pytest.param([], id="a-list"),
        ],
    )
    def test_a_commit_of_an_unexpected_shape_is_a_github_error(
        self, capsys: pytest.CaptureFixture[str], payload: object
    ) -> None:
        routes = happy_routes()
        routes[COMMIT] = [api(200, payload)]
        outcome = gate(capsys, routes)
        assert outcome.code == 4
        assert outcome.err.startswith(f"GitHub API error (HTTP 200) on GET {COMMIT[1]}: unexpected response: ")


# ---------------------------------------------------------------------------
# Responses of an unexpected shape and failed calls, at every read
# ---------------------------------------------------------------------------


class TestGitHubFailures:
    @pytest.mark.parametrize("status", [401, 403, 500, 502, 301])
    def test_e_gate_14_the_first_read_fails_with_any_status_but_404(
        self, capsys: pytest.CaptureFixture[str], status: int
    ) -> None:
        routes = happy_routes()
        routes[PULL] = [api(status, {"message": "Bad credentials"})]
        outcome = gate(capsys, routes)
        refused(outcome, f"GitHub API error (HTTP {status}) on GET {PULL_PATH}: Bad credentials", code=4, passed=0)

    def test_the_message_of_a_failure_without_one_is_named(self, capsys: pytest.CaptureFixture[str]) -> None:
        routes = happy_routes()
        routes[PULL] = [ro.RawResponse(502, b"<html>Bad gateway</html>")]
        outcome = gate(capsys, routes)
        assert outcome.err == f"GitHub API error (HTTP 502) on GET {PULL_PATH}: no message in the response\n"

    @pytest.mark.parametrize("payload", [{"message": 5}, {"message": None}, ["message"], "message"])
    def test_a_message_that_is_not_text_is_not_used(self, capsys: pytest.CaptureFixture[str], payload: object) -> None:
        routes = happy_routes()
        routes[PULL] = [api(500, payload)]
        outcome = gate(capsys, routes)
        assert outcome.err == f"GitHub API error (HTTP 500) on GET {PULL_PATH}: no message in the response\n"

    @pytest.mark.parametrize(
        "changes",
        [
            pytest.param({"state": None}, id="state"),
            pytest.param({"merged": None}, id="merged"),
            pytest.param({"draft": "no"}, id="draft"),
            pytest.param({"title": 5}, id="title"),
            pytest.param({"base": {}}, id="base-ref"),
            pytest.param({"base": None}, id="base"),
            pytest.param({"head": {}}, id="head-sha"),
            pytest.param({"head": {"sha": 5}}, id="head-sha-number"),
            pytest.param({"head": {"sha": "4e5f6a7"}}, id="head-sha-short"),
            pytest.param({"head": {"sha": "../../../x"}}, id="head-sha-path"),
            pytest.param({"head": {"sha": "A" * 40}}, id="head-sha-uppercase"),
        ],
    )
    def test_a_pull_request_of_an_unexpected_shape_is_a_github_error_not_a_traceback(
        self, capsys: pytest.CaptureFixture[str], changes: dict[str, Any]
    ) -> None:
        outcome = gate(capsys, with_pull_request(**changes))
        assert outcome.code == 4
        assert outcome.err.startswith(f"GitHub API error (HTTP 200) on GET {PULL_PATH}: unexpected response: ")
        assert outcome.transport.writes == []

    @pytest.mark.parametrize("body", [b"", b"not json", b"\x80", b"[" * 100_000, b"{" + b'"a":' * 5])
    def test_a_body_that_is_not_json_is_a_github_error_not_a_traceback(
        self, capsys: pytest.CaptureFixture[str], body: bytes
    ) -> None:
        routes = happy_routes()
        routes[PULL] = [ro.RawResponse(200, body)]
        outcome = gate(capsys, routes)
        assert outcome.code == 4
        assert outcome.err.startswith(f"GitHub API error (HTTP 200) on GET {PULL_PATH}: unexpected response: ")

    @pytest.mark.parametrize(
        "failure",
        [
            pytest.param(ConnectionResetError("Connection reset by peer"), id="reset"),
            pytest.param(TimeoutError("timed out"), id="timeout"),
            pytest.param(http.client.RemoteDisconnected("Remote end closed connection"), id="disconnect"),
            pytest.param(http.client.IncompleteRead(b"abc", 5), id="incomplete-read"),
            pytest.param(ValueError("Invalid header value"), id="invalid-header"),
        ],
    )
    @pytest.mark.parametrize(
        "route", [PULL, RULES, CONTENTS, CHECKS, MERGE, COMMIT], ids=lambda key: key[0] + key[1][-20:]
    )
    def test_a_failing_connection_is_a_github_error_at_every_call(
        self, capsys: pytest.CaptureFixture[str], route: Key, failure: BaseException
    ) -> None:
        routes = happy_routes()
        routes[route] = [failure]
        outcome = gate(capsys, routes)
        assert outcome.code == 4
        assert outcome.err == (f"GitHub API error (HTTP 0) on {route[0]} {route[1]}: request failed: {failure}\n")


# ---------------------------------------------------------------------------
# AC-20: configuration and the token
# ---------------------------------------------------------------------------


class TestToken:
    @pytest.mark.parametrize("environ", [{}, {"GH_TOKEN": ""}], ids=["unset", "empty"])
    def test_ac20_e_gate_13_a_missing_token_is_a_config_error_and_nothing_is_requested(
        self, capsys: pytest.CaptureFixture[str], environ: dict[str, str]
    ) -> None:
        outcome = gate(capsys, environ=environ)
        assert outcome.err == "GH_TOKEN is not set\n"
        assert outcome.code == 3
        assert outcome.out == ""
        assert outcome.transport.sent == []

    def test_the_token_is_read_from_the_real_environment_when_none_is_injected(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("GH_TOKEN", raising=False)
        assert ro.main(["merge", "--repo", REPO, "--pr", str(NUMBER)], transport=FakeTransport({})) == 3
        assert capsys.readouterr().err == "GH_TOKEN is not set\n"

    @pytest.mark.parametrize(
        "failure",
        [
            pytest.param(OSError(f"cannot reach host with Authorization: Bearer {TOKEN}"), id="in-the-text"),
            pytest.param(ValueError(f"Invalid header value b'Bearer {TOKEN}'"), id="invalid-header-value"),
            pytest.param(OSError(f"{TOKEN}{TOKEN}"), id="twice"),
        ],
    )
    def test_ac20_the_token_is_masked_in_the_text_of_a_failure(
        self, capsys: pytest.CaptureFixture[str], failure: BaseException
    ) -> None:
        routes = happy_routes()
        routes[PULL] = [failure]
        outcome = gate(capsys, routes)
        assert outcome.code == 4
        assert "***" in outcome.err
        assert TOKEN not in outcome.err

    def test_ac20_the_authorization_header_is_masked_whatever_the_transport_prints(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        class EchoingTransport:
            def send(self, method: str, path: str, headers: Mapping[str, str], body: bytes | None) -> ro.RawResponse:
                raise OSError(f"{method} {path} failed with headers {dict(headers)}")

        code = ro.main(
            ["merge", "--repo", REPO, "--pr", str(NUMBER), "--pyproject", str(PYPROJECT)],
            environ={"GH_TOKEN": TOKEN},
            transport=EchoingTransport(),
            sleep=lambda seconds: None,
        )
        captured = capsys.readouterr()
        assert code == 4
        assert "'Authorization': 'Bearer ***'" in captured.err
        assert TOKEN not in captured.out + captured.err

    def test_ac20_a_response_that_echoes_the_token_is_masked(self, capsys: pytest.CaptureFixture[str]) -> None:
        routes = happy_routes()
        routes[MERGE] = [api(422, {"message": f"bad credentials {TOKEN}"})]
        outcome = gate(capsys, routes)
        assert outcome.err == "merge rejected by GitHub (HTTP 422): bad credentials ***\n"

    def test_the_client_masks_the_token_in_the_error_it_builds_without_the_reporter(self) -> None:
        client = ro.GitHubClient(FakeTransport({}), TOKEN)
        error = client.failure(500, "GET", f"/x/{TOKEN}", f"boom {TOKEN} and {TOKEN}")
        assert str(error) == "GitHub API error (HTTP 500) on GET /x/***: boom *** and ***"
        assert error.annotation_text == f"E-GATE-14 {error}"

    def test_the_client_masks_the_token_in_a_response_message_without_the_reporter(self) -> None:
        client = ro.GitHubClient(FakeTransport({PULL: [api(422, {"message": f"bad credentials {TOKEN}"})]}), TOKEN)
        response = client.get(PULL_PATH)
        assert response.message == "bad credentials ***"
        with pytest.raises(ro.GitHubError) as excinfo:
            response.ensure_ok()
        assert str(excinfo.value) == f"GitHub API error (HTTP 422) on GET {PULL_PATH}: bad credentials ***"

    def test_the_client_masks_the_token_in_a_failed_request_without_the_reporter(self) -> None:
        client = ro.GitHubClient(FakeTransport({PULL: [OSError(f"cannot reach host, token {TOKEN}")]}), TOKEN)
        with pytest.raises(ro.GitHubError) as excinfo:
            client.get(PULL_PATH)
        assert (
            str(excinfo.value)
            == f"GitHub API error (HTTP 0) on GET {PULL_PATH}: request failed: cannot reach host, token ***"
        )

    @pytest.mark.parametrize("scenario", ["merged", "dry-run", "refused", "failed", "alarm"])
    def test_ac20_the_token_never_reaches_stdout_stderr_or_the_summary(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path, scenario: str
    ) -> None:
        routes = happy_routes()
        args: list[str] = []
        if scenario == "dry-run":
            args = ["--dry-run"]
        elif scenario == "refused":
            routes = with_checks(without("PR title"))
        elif scenario == "failed":
            routes[MERGE] = [OSError(f"Authorization: Bearer {TOKEN}")]
        elif scenario == "alarm":
            routes[COMMIT] = [api(200, commit_payload(f"wrong {TOKEN}"))]
        summary = tmp_path / "summary.md"
        environ = {"GH_TOKEN": TOKEN, "GITHUB_ACTIONS": "true", "GITHUB_STEP_SUMMARY": str(summary)}
        outcome = gate(capsys, routes, extra_args=args, environ=environ)
        assert TOKEN not in outcome.out + outcome.err
        assert TOKEN not in summary.read_text(encoding="utf-8")


class TestApiUrl:
    def test_the_default_is_the_public_api(self) -> None:
        assert ro.DEFAULT_API_URL == "https://api.github.com"

    @pytest.mark.parametrize(
        ("url", "host", "port", "prefix"),
        [
            ("https://api.github.com", "api.github.com", None, ""),
            ("https://api.github.com/", "api.github.com", None, ""),
            ("https://ghe.example.test:8443/api/v3", "ghe.example.test", 8443, "/api/v3"),
            ("https://ghe.example.test/api/v3/", "ghe.example.test", None, "/api/v3"),
        ],
    )
    def test_an_https_url_is_split_into_host_port_and_path_prefix(
        self, url: str, host: str, port: int | None, prefix: str
    ) -> None:
        assert ro.parse_api_url(url) == ro.ApiEndpoint(host, port, prefix)

    @pytest.mark.parametrize(
        "url",
        [
            "http://api.github.com",
            "ftp://api.github.com",
            "api.github.com",
            "https://",
            "https:///api/v3",
            "https://host:notaport",
            "https://[::1",
            "",
        ],
    )
    def test_a_url_that_is_not_https_with_a_host_is_a_config_error(
        self, capsys: pytest.CaptureFixture[str], url: str
    ) -> None:
        outcome = gate(capsys, environ={"GH_TOKEN": TOKEN, "GITHUB_API_URL": url})
        assert outcome.code == 3
        assert outcome.err == f"config error: GITHUB_API_URL must be an https URL with a host, got {json.dumps(url)}\n"
        assert outcome.transport.sent == []

    def test_the_url_text_in_the_error_is_a_json_string_so_it_cannot_start_a_command(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        outcome = gate(capsys, environ={"GH_TOKEN": TOKEN, "GITHUB_API_URL": "x\n::error::forged"})
        assert outcome.err.count("\n") == 1
        assert outcome.err.startswith("config error: GITHUB_API_URL must be an https URL with a host, got ")


class FakeResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body


class FakeConnection:
    """Stands in for ``http.client.HTTPSConnection``: records how it was used and answers from the class."""

    instances: ClassVar[list[FakeConnection]] = []
    reply: ClassVar[FakeResponse | BaseException] = FakeResponse(200, b"{}")

    def __init__(self, host: str, port: int | None = None, timeout: float | None = None) -> None:
        self.host, self.port, self.timeout = host, port, timeout
        self.closed = False
        self.requested: tuple[str, str, bytes | None, dict[str, str]] | None = None
        FakeConnection.instances.append(self)

    def request(self, method: str, url: str, body: bytes | None = None, headers: dict[str, str] | None = None) -> None:
        self.requested = (method, url, body, dict(headers or {}))

    def getresponse(self) -> FakeResponse:
        if isinstance(FakeConnection.reply, BaseException):
            raise FakeConnection.reply
        return FakeConnection.reply

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_connection(monkeypatch: pytest.MonkeyPatch) -> type[FakeConnection]:
    FakeConnection.instances = []
    FakeConnection.reply = FakeResponse(200, b"{}")
    monkeypatch.setattr(http.client, "HTTPSConnection", FakeConnection)
    return FakeConnection


class TestHttpsTransport:
    def test_a_request_goes_to_the_host_and_port_with_the_prefix_and_the_timeout(
        self, fake_connection: type[FakeConnection]
    ) -> None:
        fake_connection.reply = FakeResponse(201, b'{"a":1}')
        transport = ro.HttpsTransport(ro.parse_api_url("https://ghe.example.test:8443/api/v3"))
        reply = transport.send("PUT", "/repos/a/b/pulls/1/merge", {"X": "y"}, b"{}")
        assert reply == ro.RawResponse(201, b'{"a":1}')
        (connection,) = fake_connection.instances
        assert (connection.host, connection.port, connection.timeout) == (
            "ghe.example.test",
            8443,
            ro.REQUEST_TIMEOUT_SECONDS,
        )
        assert connection.requested == ("PUT", "/api/v3/repos/a/b/pulls/1/merge", b"{}", {"X": "y"})
        assert connection.closed

    def test_the_connection_is_closed_when_the_request_fails(self, fake_connection: type[FakeConnection]) -> None:
        fake_connection.reply = ConnectionResetError("reset")
        transport = ro.HttpsTransport(ro.parse_api_url(ro.DEFAULT_API_URL))
        with pytest.raises(ConnectionResetError):
            transport.send("GET", "/repos/a/b", {}, None)
        assert fake_connection.instances[0].closed

    def test_main_without_an_injected_transport_talks_https_to_github_api_url(
        self, capsys: pytest.CaptureFixture[str], fake_connection: type[FakeConnection]
    ) -> None:
        fake_connection.reply = OSError("no route to host")
        argv = ["merge", "--repo", REPO, "--pr", str(NUMBER), "--pyproject", str(PYPROJECT)]
        assert ro.main(argv, environ={"GH_TOKEN": TOKEN}) == 4
        assert (
            capsys.readouterr().err
            == f"GitHub API error (HTTP 0) on GET {PULL_PATH}: request failed: no route to host\n"
        )
        (connection,) = fake_connection.instances
        assert (connection.host, connection.port) == ("api.github.com", None)
        assert connection.requested is not None
        assert connection.requested[:2] == ("GET", PULL_PATH)

    def test_main_honours_github_api_url(
        self, capsys: pytest.CaptureFixture[str], fake_connection: type[FakeConnection]
    ) -> None:
        fake_connection.reply = FakeResponse(404, b'{"message": "Not Found"}')
        argv = ["merge", "--repo", REPO, "--pr", str(NUMBER), "--pyproject", str(PYPROJECT)]
        environ = {"GH_TOKEN": TOKEN, "GITHUB_API_URL": "https://ghe.example.test/api/v3"}
        assert ro.main(argv, environ=environ) == 1
        assert capsys.readouterr().err == f"PR #{NUMBER} not found in {REPO}\n"
        assert fake_connection.instances[0].host == "ghe.example.test"


# ---------------------------------------------------------------------------
# Annotations (Section 7.3) and the job summary (Section 5.6)
# ---------------------------------------------------------------------------

ACTIONS = {"GH_TOKEN": TOKEN, "GITHUB_ACTIONS": "true"}


def annotation_lines(outcome: Outcome) -> list[str]:
    return [line for line in outcome.stdout_lines if line.startswith("::")]


class TestAnnotations:
    def test_an_error_is_an_annotation_with_its_id_and_the_same_message_as_stderr(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        outcome = gate(capsys, with_checks(without("PR title")), environ=ACTIONS)
        message = f"required checks are not green on {HEAD_SHA7}: PR title: missing"
        assert annotation_lines(outcome) == [f"::error::E-GATE-06 {message}"]
        assert outcome.err == f"{message}\n"

    @pytest.mark.parametrize("actions", [None, "false", "True", "1", ""])
    def test_there_is_no_annotation_unless_github_actions_is_exactly_true(
        self, capsys: pytest.CaptureFixture[str], actions: str | None
    ) -> None:
        environ = {"GH_TOKEN": TOKEN} if actions is None else {**ACTIONS, "GITHUB_ACTIONS": actions}
        outcome = gate(capsys, with_checks(without("PR title")), environ=environ)
        assert annotation_lines(outcome) == []
        assert outcome.code == 1

    def test_every_refusal_kind_is_annotated_with_its_catalog_id(self, capsys: pytest.CaptureFixture[str]) -> None:
        routes = happy_routes()
        routes[PULL] = [api(404, {})]
        assert annotation_lines(gate(capsys, routes, environ=ACTIONS)) == [
            f"::error::E-GATE-01 PR #{NUMBER} not found in {REPO}"
        ]
        assert annotation_lines(gate(capsys, environ={"GITHUB_ACTIONS": "true"})) == [
            "::error::E-GATE-13 GH_TOKEN is not set"
        ]

    def test_a_config_error_from_the_rules_is_annotated_without_an_id(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        outcome = gate(capsys, environ=ACTIONS, pyproject=tmp_path / "pyproject.toml")
        assert annotation_lines(outcome) == ["::error::config error: pyproject.toml not found"]

    def test_the_annotation_escapes_percent_carriage_return_and_line_feed_and_stderr_keeps_the_text(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        routes = happy_routes()
        routes[MERGE] = [api(422, {"message": "first 100%\nsecond"})]
        outcome = gate(capsys, routes, environ=ACTIONS)
        assert annotation_lines(outcome) == [
            "::error::E-GATE-10 merge rejected by GitHub (HTTP 422): first 100%25%0Asecond"
        ]
        assert outcome.err == "merge rejected by GitHub (HTTP 422): first 100%\nsecond\n"
        routes = happy_routes()
        routes[COMMIT] = [api(200, commit_payload("a%b\rc"))]
        outcome = gate(capsys, routes, environ=ACTIONS)
        assert annotation_lines(outcome) == [
            f'::error::E-GATE-12 merged commit {MERGE_SHA7} has subject "a%25b%0Dc", expected "{FINAL_TITLE}"'
        ]

    def test_a_branch_name_that_looks_like_a_command_cannot_start_one(self, capsys: pytest.CaptureFixture[str]) -> None:
        outcome = gate(capsys, with_pull_request(base={"ref": "a%0A::error::forged"}), environ=ACTIONS)
        assert annotation_lines(outcome) == [
            f"::error::E-GATE-04 PR #{NUMBER} targets a%250A::error::forged; this gate merges only into main"
        ]

    def test_w_gate_01_is_a_warning_annotation_and_the_gate_goes_on(self, capsys: pytest.CaptureFixture[str]) -> None:
        routes = happy_routes()
        routes[RULES] = [api(200, [status_rule([*STATIC_CONTEXTS, *TESTS_CONTEXTS[:-1]])])]
        outcome = gate(capsys, routes, environ=ACTIONS)
        message = (
            f'required check "{NEWEST_TESTS_CONTEXT}" is declared in pyproject.toml but missing from the main '
            "ruleset; the gate requires it anyway; add it (docs/releasing.md)"
        )
        assert annotation_lines(outcome) == [f"::warning::W-GATE-01 {message}"]
        assert outcome.err == f"{message}\n"
        assert outcome.code == 0


class TestWarningAnnotation:
    def test_w_gate_01_escapes_percent_carriage_return_and_line_feed_and_stderr_keeps_the_text(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        ro.Reporter({"GITHUB_ACTIONS": "true"}).warn(
            ro.DECLARED_NOT_REQUIRED, context="Tests (100%\r\n%0A)", base="main"
        )
        captured = capsys.readouterr()
        message = (
            'required check "Tests (100%\r\n%0A)" is declared in pyproject.toml but missing from the main '
            "ruleset; the gate requires it anyway; add it (docs/releasing.md)"
        )
        assert captured.err == f"{message}\n"
        assert captured.out.splitlines() == [
            '::warning::W-GATE-01 required check "Tests (100%25%0D%0A%250A)" is declared in pyproject.toml but '
            "missing from the main ruleset; the gate requires it anyway; add it (docs/releasing.md)"
        ]

    def test_w_gate_01_through_the_gate_escapes_a_percent_in_the_base_branch(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        base = "rel%ease"
        routes = with_pull_request(base={"ref": base})
        routes[("GET", f"/repos/{REPO}/rules/branches/rel%25ease?per_page={PAGE_SIZE}&page=1")] = [
            api(200, [status_rule([*STATIC_CONTEXTS, *TESTS_CONTEXTS[:-1]])])
        ]
        del routes[RULES]
        outcome = gate(capsys, routes, environ=ACTIONS, extra_args=["--base", base])
        assert outcome.code == 0
        assert annotation_lines(outcome) == [
            f'::warning::W-GATE-01 required check "{NEWEST_TESTS_CONTEXT}" is declared in pyproject.toml but '
            "missing from the rel%25ease ruleset; the gate requires it anyway; add it (docs/releasing.md)"
        ]
        assert f"missing from the {base} ruleset" in outcome.err


def summary_text(*rows: tuple[str, str]) -> str:
    table = "".join(f"| {field} | {value} |\n" for field, value in rows)
    return f"### Merge to main\n| Field | Value |\n|---|---|\n{table}\n"


def run_with_summary(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    routes: Mapping[Key, Sequence[Reply]] | None = None,
    **kwargs: Any,
) -> tuple[Outcome, str]:
    summary = tmp_path / "summary.md"
    outcome = gate(capsys, routes, environ={"GH_TOKEN": TOKEN, "GITHUB_STEP_SUMMARY": str(summary)}, **kwargs)
    return outcome, summary.read_text(encoding="utf-8") if summary.exists() else ""


class TestSummary:
    def test_ac_5_6_a_merge_is_summarised(self, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
        _, text = run_with_summary(capsys, tmp_path)
        assert text == summary_text(
            ("PR", f"#{NUMBER}"),
            ("Head", HEAD_SHA7),
            ("Commit title", FINAL_TITLE),
            ("Required checks", f"{len(ALL_CONTEXTS)} of {len(ALL_CONTEXTS)} green"),
            ("Result", f"merged as {MERGE_SHA7}"),
        )

    def test_a_dry_run_is_summarised(self, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
        _, text = run_with_summary(capsys, tmp_path, extra_args=["--dry-run"])
        assert text.splitlines()[-2] == "| Result | dry run: would merge |"
        assert text.count("| Result |") == 1

    def test_a_refusal_is_summarised_with_the_checks_that_were_green(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        _, text = run_with_summary(capsys, tmp_path, with_checks(without("PR title")))
        message = f"required checks are not green on {HEAD_SHA7}: PR title: missing"
        assert text == summary_text(
            ("PR", f"#{NUMBER}"),
            ("Head", HEAD_SHA7),
            ("Commit title", FINAL_TITLE),
            ("Required checks", f"{len(ALL_CONTEXTS) - 1} of {len(ALL_CONTEXTS)} green"),
            ("Result", f"refused: E-GATE-06 {message}"),
        )

    @pytest.mark.parametrize(
        ("routes", "rows"),
        [
            pytest.param(
                {PULL: [api(404, {})]},
                [("Result", f"refused: E-GATE-01 PR #{NUMBER} not found in {REPO}")],
                id="before-the-head-is-known",
            ),
            pytest.param(
                with_pull_request(draft=True),
                [
                    ("Head", HEAD_SHA7),
                    ("Result", f"refused: E-GATE-03 PR #{NUMBER} is a draft; mark it ready for review first"),
                ],
                id="before-the-title-is-known",
            ),
        ],
    )
    def test_a_refusal_lists_only_what_was_known_by_then(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
        routes: Mapping[Key, Sequence[Reply]],
        rows: list[tuple[str, str]],
    ) -> None:
        _, text = run_with_summary(capsys, tmp_path, routes)
        assert text == summary_text(("PR", f"#{NUMBER}"), *rows)

    def test_the_post_merge_alarm_is_summarised_as_a_refusal_with_its_id(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        routes = happy_routes()
        routes[COMMIT] = [api(200, commit_payload("other"))]
        outcome, text = run_with_summary(capsys, tmp_path, routes)
        assert outcome.code == 5
        assert text.splitlines()[-2].startswith("| Result | refused: E-GATE-12 merged commit ")

    def test_text_from_a_pull_request_cannot_break_out_of_its_table_cell(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        title = "docs: use a|b, `code`, *em*, _it_, ~~x~~, [l](u) and <b>bold</b> \\ here"
        routes = with_pull_request(title=title)
        routes[COMMIT] = [api(200, commit_payload(f"{title} (#{NUMBER})"))]
        _, text = run_with_summary(capsys, tmp_path, routes)
        cell = (
            "docs: use a\\|b, \\`code\\`, \\*em\\*, \\_it\\_, \\~\\~x\\~\\~, "
            "\\[l\\](u) and \\<b\\>bold\\</b\\> \\\\ here "
            f"(#{NUMBER})"
        )
        assert f"| Commit title | {cell} |\n" in text
        assert all(
            line.count("|") - line.count("\\|") == 3 for line in text.splitlines() if line.startswith("| Commit")
        )

    @pytest.mark.parametrize(
        "environ", [{"GH_TOKEN": TOKEN}, {"GH_TOKEN": TOKEN, "GITHUB_STEP_SUMMARY": ""}], ids=["unset", "empty"]
    )
    def test_nothing_is_written_when_github_step_summary_is_not_set(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        environ: dict[str, str],
    ) -> None:
        monkeypatch.chdir(tmp_path)
        outcome = gate(capsys, environ=environ)
        assert outcome.code == 0
        assert list(tmp_path.iterdir()) == []

    def test_the_summary_is_appended_not_replaced(self, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
        summary = tmp_path / "summary.md"
        summary.write_text("earlier step\n", encoding="utf-8")
        gate(capsys, environ={"GH_TOKEN": TOKEN, "GITHUB_STEP_SUMMARY": str(summary)})
        assert summary.read_text(encoding="utf-8").startswith("earlier step\n### Merge to main\n")

    def test_a_summary_that_cannot_be_written_turns_a_success_into_a_config_error(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        path = tmp_path / "missing" / "summary.md"
        outcome = gate(capsys, environ={"GH_TOKEN": TOKEN, "GITHUB_STEP_SUMMARY": str(path)})
        assert outcome.code == 3
        assert outcome.err == f"error: cannot write GITHUB_STEP_SUMMARY {path}: No such file or directory\n"
        assert outcome.stdout_lines[-1] == f"merged PR #{NUMBER} as {MERGE_SHA7}: {FINAL_TITLE}"

    def test_a_summary_that_cannot_be_written_never_hides_a_refusal(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        path = tmp_path / "missing" / "summary.md"
        outcome = gate(
            capsys, with_checks(without("PR title")), environ={"GH_TOKEN": TOKEN, "GITHUB_STEP_SUMMARY": str(path)}
        )
        assert outcome.code == 1
        assert outcome.err == (
            f"required checks are not green on {HEAD_SHA7}: PR title: missing\n"
            f"error: cannot write GITHUB_STEP_SUMMARY {path}: No such file or directory\n"
        )

    def test_a_summary_that_cannot_be_written_never_hides_the_post_merge_alarm(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        routes = happy_routes()
        routes[COMMIT] = [api(200, commit_payload("other"))]
        path = tmp_path / "missing" / "summary.md"
        outcome = gate(capsys, routes, environ={"GH_TOKEN": TOKEN, "GITHUB_STEP_SUMMARY": str(path)})
        assert outcome.code == 5

    def test_the_summary_is_written_even_without_a_token(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        summary = tmp_path / "summary.md"
        outcome = gate(capsys, environ={"GITHUB_STEP_SUMMARY": str(summary)})
        assert outcome.code == 3
        assert summary.read_text(encoding="utf-8") == summary_text(
            ("PR", f"#{NUMBER}"), ("Result", "refused: E-GATE-13 GH\\_TOKEN is not set")
        )


# ---------------------------------------------------------------------------
# The command line: usage errors and --help
# ---------------------------------------------------------------------------

MERGE_HELP = """\
usage: release_ops.py merge [-h] --repo OWNER/NAME --pr N [--base BRANCH] [--run-url URL] [--dry-run] [--pyproject PATH]

options:
  -h, --help         show this help message and exit
  --repo OWNER/NAME  repository, for example matthew-dresden/devbench
  --pr N             pull request number
  --base BRANCH      branch the gate merges into (default: main)
  --run-url URL      workflow run URL written into the commit body
  --dry-run          run every check and print the planned commit; do not merge
  --pyproject PATH   path to pyproject.toml (default: pyproject.toml)

exit codes: 0 merged or would merge, 1 refused, 2 usage, 3 config, 4 GitHub error, 5 post-merge check failed
"""

TOP_HELP = """\
usage: release_ops.py [-h] {merge} ...

Merge gate for main. Needs GH_TOKEN.

positional arguments:
  {merge}
    merge     validate a PR and squash-merge it into main

options:
  -h, --help  show this help message and exit
"""

TERMINAL_WIDTHS = [
    pytest.param("40", id="columns-40"),
    pytest.param("200", id="columns-200"),
    pytest.param(None, id="unset"),
]


def usage_exit(argv: Sequence[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    with pytest.raises(SystemExit) as excinfo:
        ro.main(list(argv), environ={"GH_TOKEN": TOKEN}, transport=FakeTransport({}))
    captured = capsys.readouterr()
    assert isinstance(excinfo.value.code, int)
    return excinfo.value.code, captured.out, captured.err


def tool_env(columns: str | None = None) -> dict[str, str]:
    """An allow-list environment for running the script: nothing the tool or argparse reads comes from outside."""
    env = {"PATH": os.environ.get("PATH", ""), "NO_COLOR": "1"}
    if columns is not None:
        env["COLUMNS"] = columns
    return env


def run_tool(
    *args: str, columns: str | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(TOOL_PATH), *args],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env=tool_env(columns) if env is None else env,
        check=False,
    )


class TestCommandLine:
    @pytest.mark.parametrize("columns", TERMINAL_WIDTHS)
    def test_merge_help_is_the_section_14_2_text_at_any_terminal_width(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, columns: str | None
    ) -> None:
        if columns is None:
            monkeypatch.delenv("COLUMNS", raising=False)
        else:
            monkeypatch.setenv("COLUMNS", columns)
        assert usage_exit(["merge", "--help"], capsys) == (0, MERGE_HELP, "")

    @pytest.mark.parametrize("columns", TERMINAL_WIDTHS)
    def test_the_script_prints_the_same_merge_help(self, columns: str | None) -> None:
        result = run_tool("merge", "--help", columns=columns)
        assert (result.returncode, result.stdout, result.stderr) == (0, MERGE_HELP, "")

    def test_the_top_level_help_lists_merge_only(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert usage_exit(["--help"], capsys) == (0, TOP_HELP, "")
        assert "publish" not in TOP_HELP

    def test_the_script_prints_the_top_level_help(self) -> None:
        result = run_tool("-h")
        assert (result.returncode, result.stdout, result.stderr) == (0, TOP_HELP, "")

    def test_the_script_without_a_token_exits_3_before_any_network_call(self) -> None:
        result = run_tool("merge", "--repo", REPO, "--pr", "7")
        assert (result.returncode, result.stdout, result.stderr) == (3, "", "GH_TOKEN is not set\n")

    @pytest.mark.parametrize(
        "argv",
        [
            pytest.param([], id="no-subcommand"),
            pytest.param(["publish"], id="publish-is-not-here-yet"),
            pytest.param(["merge", "--pr", "7"], id="no-repo"),
            pytest.param(["merge", "--repo", REPO], id="no-pr"),
            pytest.param(["merge", "--repo", REPO, "--pr", "7", "--bogus"], id="unknown-option"),
        ],
    )
    def test_usage_errors_exit_2_with_the_usage_line(self, capsys: pytest.CaptureFixture[str], argv: list[str]) -> None:
        code, out, err = usage_exit(argv, capsys)
        assert code == 2
        assert out == ""
        assert err.startswith("usage: release_ops.py")

    @pytest.mark.parametrize(
        "pr",
        ["0", "-1", "+7", "7.5", "abc", "", " 7", "7 ", "1_0", "\u0663", "\uff17", "07", "0x7", "1e3", "7\n"],
    )
    def test_r10_the_tool_itself_requires_a_positive_integer_pull_request_number(
        self, capsys: pytest.CaptureFixture[str], pr: str
    ) -> None:
        code, _, err = usage_exit(["merge", "--repo", REPO, "--pr", pr], capsys)
        assert code == 2
        assert "argument --pr: must be a positive integer, got " in err

    @pytest.mark.parametrize(
        "repo",
        [
            "devbench",
            "a/b/c",
            "/devbench",
            "owner/",
            "ow ner/name",
            "owner/na me",
            "owner/..",
            "../name",
            "owner/.",
            "o;x/n",
            "o/n\n",
            "",
        ],
    )
    def test_a_repository_that_is_not_owner_slash_name_is_a_usage_error(
        self, capsys: pytest.CaptureFixture[str], repo: str
    ) -> None:
        code, _, err = usage_exit(["merge", "--repo", repo, "--pr", "7"], capsys)
        assert code == 2
        assert "argument --repo: must be OWNER/NAME, got " in err

    @pytest.mark.parametrize("repo", ["matthew-dresden/devbench", "o/.github", "a_b/c.d-e", "O/N"])
    def test_ordinary_repository_names_are_accepted(self, capsys: pytest.CaptureFixture[str], repo: str) -> None:
        routes = {("GET", f"/repos/{repo}/pulls/{NUMBER}"): [api(404, {})]}
        argv = ["merge", "--repo", repo, "--pr", str(NUMBER), "--pyproject", str(PYPROJECT)]
        assert ro.main(argv, environ={"GH_TOKEN": TOKEN}, transport=FakeTransport(routes)) == 1
        assert capsys.readouterr().err == f"PR #{NUMBER} not found in {repo}\n"

    @pytest.mark.parametrize(
        "run_url",
        [
            "http://github.com/x",
            "ftp://x",
            "github.com/x",
            "https://",
            "https://x y",
            "https://x\ny",
            "https://x\x00y",
            "https://x\u2028y",
            "",
            "https://x\x7fy",
        ],
    )
    def test_a_run_url_must_be_an_https_url_without_whitespace_or_control_characters(
        self, capsys: pytest.CaptureFixture[str], run_url: str
    ) -> None:
        code, _, err = usage_exit(["merge", "--repo", REPO, "--pr", "7", "--run-url", run_url], capsys)
        assert code == 2
        assert "argument --run-url: must be an https URL without whitespace or control characters, got " in err

    @pytest.mark.parametrize("base", ["", " main", "ma in", "main\n", "ma\x00in"])
    def test_a_base_branch_must_be_a_name_without_whitespace_or_control_characters(
        self, capsys: pytest.CaptureFixture[str], base: str
    ) -> None:
        code, _, err = usage_exit(["merge", "--repo", REPO, "--pr", "7", "--base", base], capsys)
        assert code == 2
        assert "argument --base: must be a branch name without whitespace or control characters, got " in err

    def test_the_pull_request_number_in_every_path_is_the_parsed_integer(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        transport = FakeTransport({("GET", f"/repos/{REPO}/pulls/70"): [api(404, {})]})
        argv = ["merge", "--repo", REPO, "--pr", "70", "--pyproject", str(PYPROJECT)]
        assert ro.main(argv, environ={"GH_TOKEN": TOKEN}, transport=transport) == 1
        capsys.readouterr()


# ---------------------------------------------------------------------------
# What the tool imports and writes, and the contracts with its siblings
# ---------------------------------------------------------------------------

SIBLINGS = {"conventional_title", "python_versions"}


class TestSourceContract:
    def test_the_tool_imports_only_the_standard_library_and_its_two_sibling_tools(self) -> None:
        tree = ast.parse(TOOL_PATH.read_text(encoding="utf-8"), filename=str(TOOL_PATH))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0, "relative imports are not the standard library"
                assert node.module is not None
                imported.add(node.module.split(".")[0])
        assert imported >= SIBLINGS
        assert imported <= set(sys.stdlib_module_names) | SIBLINGS, sorted(imported - set(sys.stdlib_module_names))
        assert "devbench" not in imported, "the gate runs without the project installed"

    @pytest.mark.parametrize("forbidden", ["subprocess", "os.system", "eval(", "exec(", "HTTPConnection(", "urlopen"])
    def test_the_tool_runs_no_command_and_makes_no_plain_http_call(self, forbidden: str) -> None:
        code = [
            line for line in TOOL_PATH.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#")
        ]
        assert not [line for line in code if forbidden in line]

    @pytest.mark.parametrize("name", ["GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_PATH", "GITHUB_STATE"])
    def test_the_tool_never_writes_a_runner_command_file(self, name: str) -> None:
        assert name not in TOOL_PATH.read_text(encoding="utf-8")

    def test_the_good_conclusions_mirror_the_ones_devbench_counts_as_green(self) -> None:
        tree = ast.parse(GIT_OPS.read_text(encoding="utf-8"))
        literal: frozenset[str] | None = None
        for node in tree.body:
            if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == "_GOOD_CHECK_CONCLUSIONS":
                assert isinstance(node.value, ast.Call)
                literal = frozenset(ast.literal_eval(node.value.args[0]))
        assert literal is not None
        assert ro.GOOD_CONCLUSIONS == literal == {"success", "neutral", "skipped"}

    def test_the_poll_limits_are_the_documented_constants(self) -> None:
        assert (ro.MERGEABLE_POLL_ATTEMPTS, ro.MERGEABLE_POLL_DELAY_SECONDS) == (5, 3)

    def test_the_labels_the_tool_leaves_out_are_the_ones_its_siblings_put_first(self) -> None:
        # E-GATE-05 and E-GATE-15 embed a reason that starts with its tool's own label; if a sibling changes
        # the label, the strip would silently stop working, so this fails first.
        reason = ct.validate("Feat: x", ct.load_rules(PYPROJECT)).reason
        assert reason is not None
        assert reason.startswith(ro.TITLE_REASON_PREFIX)
        assert ro.TITLE_REASON_PREFIX == ct.INVALID_PREFIX == "invalid PR title: "
        with pytest.raises(pv.PythonVersionsError) as excinfo:
            pv.parse_python_versions("", source="pyproject.toml")
        assert str(excinfo.value).startswith(ro.PYTHON_VERSIONS_ERROR_PREFIX)
        assert ro.PYTHON_VERSIONS_ERROR_PREFIX == "error: "

    def test_the_tool_uses_the_title_tools_own_escape_helper_for_annotations(self) -> None:
        assert ro.escape_annotation is ct.escape_annotation
        assert ct.escape_annotation("a%b\r\nc") == "a%25b%0D%0Ac"
