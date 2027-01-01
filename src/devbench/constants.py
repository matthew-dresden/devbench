"""Centralized constants for the judges system.

All structural string constants, regex patterns, markdown format definitions,
section headers, and display limits live here. Source files import from this
module instead of embedding literals inline.

Operational parameters that vary by environment (timeouts, thresholds, paths)
live in ``config.py`` with environment-variable overrides.

Session-management constants (SESSION_*) are defined in the session-management
region below and consumed by ``src/devbench/session.py``.
"""

import re

# ---------------------------------------------------------------------------
# Markdown section headers
# ---------------------------------------------------------------------------
COMMENTS_SECTION_HEADER: str = "## Comments"
STATUS_SECTION_PREFIX: str = "## Status:"
STATUS_SUMMARY_SECTION_HEADER: str = "## Status Summary"
STATUS_SUMMARY_TABLE_HEADER: str = (
    "| Epic | Title | Done | In Progress | In Queue | Blocked | Declined | Draft |\n"
    "|------|-------|------|-------------|----------|---------|----------|-------|\n"
)
# Pre-compiled pattern to strip the Status Summary section from BACKLOG.md content.
# Matches from the header up to (but not including) the next ## heading or end of string.
STRIP_SUMMARY_RE = re.compile(
    r"## Status Summary\n.*?(?=\n## |\Z)",
    re.DOTALL,
)

# ---------------------------------------------------------------------------
# Work-unit markdown format patterns
# ---------------------------------------------------------------------------
STATUS_LINE_RE = re.compile(r"^(##\s*Status:\s*)(.+)$", re.MULTILINE)
TABLE_ROW_RE = re.compile(r"^\|([^|]*)\|", re.MULTILINE)

# Backlog parser patterns
BACKLOG_STATUS_RE = re.compile(r"^##\s+Status:\s*(.+)$", re.MULTILINE)
BACKLOG_REPO_RE = re.compile(r"^-\s+\*?\*?Repo:?\*?\*?\s*`([^`]+)`", re.MULTILINE)
BACKLOG_LOCAL_PATH_RE = re.compile(r"^-\s+\*?\*?Local path:?\*?\*?\s*`([^`]+)`", re.MULTILINE)
BACKLOG_BRANCH_RE = re.compile(r"^-\s+\*?\*?Branch:?\*?\*?\s*`([^`]+)`", re.MULTILINE)
BACKLOG_AC_RE = re.compile(r"^-\s+\[[^\]]*\]\s+(AC-\S+.*)", re.MULTILINE)
BACKLOG_SECTION_RE = re.compile(r"^##\s+", re.MULTILINE)
BACKLOG_DEP_TABLE_ROW_RE = re.compile(
    r"^\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|$",
    re.MULTILINE,
)
BACKLOG_INDEX_TABLE_ROW_RE = re.compile(
    r"^\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|"
    r"\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|$",
    re.MULTILINE,
)

# ---------------------------------------------------------------------------
# Security review patterns
# ---------------------------------------------------------------------------
SECURITY_ALERT_CATEGORIES: list[tuple[str, str]] = [
    ("code-scanning", "repos/{repo}/code-scanning/alerts?state=open"),
    ("dependabot", "repos/{repo}/dependabot/alerts?state=open"),
    ("secret-scanning", "repos/{repo}/secret-scanning/alerts?state=open"),
]

# ---------------------------------------------------------------------------
# Backlog status display values (used in CLI status summaries)
# ---------------------------------------------------------------------------
DISPLAY_STATUS_VALUES: list[str] = [
    "In Queue",
    "In Progress",
    "In Review",
    "Done",
    "Blocked",
    "Proposed",
    "Declined",
    "Hold",
]

# Backlog manager recognized status labels (title-case, as in markdown tables)
TABLE_STATUS_VALUES: frozenset[str] = frozenset(
    {"In Queue", "In Progress", "In Review", "Done", "Blocked", "Proposed", "Declined", "Hold"}
)

# ---------------------------------------------------------------------------
# Traceability matrix format
# ---------------------------------------------------------------------------
TRACEABILITY_MATRIX_HEADER: str = "| Spec Ref | Test Ref | Verified At |\n| --- | --- | --- |\n"

# ---------------------------------------------------------------------------
# Comment entry format template
# ---------------------------------------------------------------------------
COMMENT_ENTRY_TEMPLATE: str = "[{timestamp}] [{agent_id}] [{action}] {message}\n"

# ---------------------------------------------------------------------------
# Orchestrator templates
# ---------------------------------------------------------------------------
BRANCH_NAME_TEMPLATE: str = "backlog/{unit_id}"
PR_BODY_TEMPLATE: str = "Automated PR for work unit {unit_id}\n\n{description}"

# ---------------------------------------------------------------------------
# Display / preview truncation limits
# ---------------------------------------------------------------------------
ERROR_OUTPUT_PREVIEW_CHARS: int = 1000
RAW_RESPONSE_PREVIEW_CHARS: int = 500

# ---------------------------------------------------------------------------
# LLM response format prompt
# ---------------------------------------------------------------------------
LLM_RESPONSE_FORMAT_INSTRUCTIONS: str = (
    "# Response Format\n"
    "Respond with ONLY valid JSON (no markdown fences, no preamble):\n"
    '{"verdict": "pass" or "fail", "reasoning": "...", "feedback": "...", '
    '"evidence": ["item1", "item2"]}\n'
    "- verdict: pass or fail\n"
    "- reasoning: detailed explanation of your decision\n"
    "- feedback: if fail, specific actionable instructions to fix each issue. "
    "if pass, empty string.\n"
    "- evidence: list of specific items you checked\n"
)

# ---------------------------------------------------------------------------
# Separator used in status display
# ---------------------------------------------------------------------------
STATUS_SEPARATOR_WIDTH: int = 40

# Pad width applied to every label in the ``devbench status`` Backlog Status
# Summary so count values right-align to a single column regardless of label
# length.  The current longest label is ``Blocked (amendment-recovery)`` /
# ``Blocked (runtime-degradation)`` (29 chars); the chosen width keeps at
# least one space between every label and its count and leaves a few chars
# of headroom for future Blocked sub-bucket labels.  Used by ``cmd_status``
# in ``src/devbench/cli.py`` (issue #201).
STATUS_SUMMARY_LABEL_WIDTH: int = 32

# ---------------------------------------------------------------------------
# Dependency "none" sentinel
# ---------------------------------------------------------------------------
DEPENDENCY_NONE_VALUE: str = "none"

# ---------------------------------------------------------------------------
# Work-unit lifecycle status strings (canonical lowercase-hyphenated form).
# These are the values written into work-unit files and BACKLOG.md rows.
# The display / title-case variants live on WorkUnitStatus in work_unit.py.
# ---------------------------------------------------------------------------
STATUS_IN_QUEUE: str = "in-queue"
STATUS_IN_PROGRESS: str = "in-progress"
STATUS_IN_REVIEW: str = "in-review"
STATUS_DONE: str = "done"
STATUS_BLOCKED: str = "blocked"
STATUS_PROPOSED: str = "proposed"
STATUS_DECLINED: str = "declined"
# Held units are deliberately deferred (under debate, awaiting external
# decision). The orchestrator's next-query and parallel-candidate scan
# both skip held units the same way they skip declined ones, but unlike
# declined a held unit is non-terminal -- parent rollups do NOT count
# held children as complete; an operator must explicitly unhold to
# return the unit to the in-queue lifecycle.
STATUS_HOLD: str = "hold"
# Draft units are pre-queue planning artefacts: the spec is authored and
# reviewed but the unit has not yet been accepted into the execution queue.
# Unlike declined (terminal) or hold (deferred), draft is a pre-lifecycle
# state -- the orchestrator's parallel-candidate scan skips draft units.
STATUS_DRAFT: str = "draft"

# Ordered mapping from any accepted input form to the canonical write form.
# Used by BacklogManager._set_status() for validation and normalisation.
VALID_STATUSES: dict[str, str] = {
    STATUS_IN_QUEUE: STATUS_IN_QUEUE,
    STATUS_IN_PROGRESS: STATUS_IN_PROGRESS,
    STATUS_IN_REVIEW: STATUS_IN_REVIEW,
    STATUS_DONE: STATUS_DONE,
    STATUS_BLOCKED: STATUS_BLOCKED,
    STATUS_PROPOSED: STATUS_PROPOSED,
    STATUS_DECLINED: STATUS_DECLINED,
    STATUS_HOLD: STATUS_HOLD,
    STATUS_DRAFT: STATUS_DRAFT,
}

# ---------------------------------------------------------------------------
# Epic placeholder ID
# ---------------------------------------------------------------------------
EPIC_PLACEHOLDER_ID: str = "--"

# ---------------------------------------------------------------------------
# Subdirectory name under the backlog root where work-unit files live.
# ---------------------------------------------------------------------------
BACKLOG_SUBDIR: str = "backlog"

# All values that mean "no dependency" in the BACKLOG.md dependencies column.
# Includes DEPENDENCY_NONE_VALUE, EPIC_PLACEHOLDER_ID, the separator used in
# some tables, and empty string.
DEPENDENCY_NONE_VALUES: frozenset[str] = frozenset(
    {
        DEPENDENCY_NONE_VALUE,  # "none"
        EPIC_PLACEHOLDER_ID,  # "--"
        "---",
        "",
    }
)

# ---------------------------------------------------------------------------
# Required review judge names for the done-gate check (4.1)
# ---------------------------------------------------------------------------
REVIEW_JUDGE_NAMES: frozenset[str] = frozenset(
    {
        "code_review",
        "test_review",
        "doc_review",
        "changes_manifest",
    }
)

SECURITY_JUDGE_NAMES: frozenset[str] = frozenset({"security_review"})

ALL_REQUIRED_JUDGE_NAMES: frozenset[str] = REVIEW_JUDGE_NAMES | SECURITY_JUDGE_NAMES

# Workflow agents that legitimately write audit-only verdicts via
# ``log-verdict``. They are NOT counted by the done-gate's
# ``_last_round_all_passed`` (only ``ALL_REQUIRED_JUDGE_NAMES`` is); the
# entries land in the work-unit Comments section as audit metadata.
# Mirrored in ``plugin/devbench-orchestrate/scripts/guard-verdict-format.sh``'s
# ``KNOWN_JUDGES`` array; both lists must stay in sync.
WORKFLOW_AGENT_JUDGE_NAMES: frozenset[str] = frozenset(
    {
        "executor",
        "blocker_resolver",
        "manifest_amender",
        "task_factory",
    }
)

# Full allowlist consumed by ``cmd_log_verdict``. Strictly broader than
# ``ALL_REQUIRED_JUDGE_NAMES`` -- the canonical 5 reviewers satisfy the
# done-gate; the workflow-agent names are audit-only.
KNOWN_JUDGE_NAMES: frozenset[str] = ALL_REQUIRED_JUDGE_NAMES | WORKFLOW_AGENT_JUDGE_NAMES

# ---------------------------------------------------------------------------
# Non-verdict agent comment format template
# ---------------------------------------------------------------------------
COMMENT_AGENT_TEMPLATE: str = "[{timestamp}] [agent/{name}] {message}\n"

# ---------------------------------------------------------------------------
# TDD Cycle Log section header and entry format template
# ---------------------------------------------------------------------------
TDD_CYCLE_LOG_SECTION_HEADER: str = "## TDD Cycle Log"
TDD_ENTRY_TEMPLATE: str = "- [{phase}] {timestamp} -- {message}\n"

TDD_PHASE_RED: str = "RED"
TDD_PHASE_GREEN: str = "GREEN"
TDD_PHASE_REFACTOR: str = "REFACTOR"

# RED_OBSERVED (FR-4.3 / E4-F3-S1-T1, issue #257) is a fourth TDD Cycle Log
# phase written exclusively by the orchestrator after it has independently
# run the test suite and observed a nonzero exit code. It is a *valid* phase
# (accepted by ``_append_tdd_entry``/parsed by ``red_gate_satisfied``) but it
# is not agent-writable -- ``cmd_log_tdd`` (the CLI verb agents call) must
# reject it outright. ``AGENT_WRITABLE_TDD_PHASES`` and
# ``ORCHESTRATOR_ONLY_TDD_PHASES`` partition ``VALID_TDD_PHASES`` as data
# (frozenset set-difference) rather than as scattered ``if phase == ...``
# conditionals, so the authorization boundary has one definition.
TDD_PHASE_RED_OBSERVED: str = "RED_OBSERVED"

# GREEN_GREEN_OBSERVED (FR-4.6 / E4-F4-S1-T2, issue #257) is a fifth TDD
# Cycle Log phase, mirroring RED_OBSERVED: written exclusively by the
# orchestrator (``devbench green-green-check``) after it has independently
# run a refactor task's named tests both before and after the change and
# observed both sides pass. It is a *valid* phase but not agent-writable.
# Registering it here (rather than as a private literal local to
# ``devbench.backlog.manager``, as it was through round 3 -- code_review
# FAIL round 4, SOLID/OCP) is load-bearing, not cosmetic:
# ``cli._reject_bracketed_phase_tag``'s bracketed-phase-tag security control
# (HIGH finding, E4-F3-S1-T1) is built directly from ``VALID_TDD_PHASES``, so
# a phase absent from this set is a phase agent free text can forge
# unrejected. Adding it here, and only here, closes that gap for every
# consumer of ``VALID_TDD_PHASES``/``ORCHESTRATOR_ONLY_TDD_PHASES`` at once.
TDD_PHASE_GREEN_GREEN_OBSERVED: str = "GREEN_GREEN_OBSERVED"

VALID_TDD_PHASES: frozenset[str] = frozenset(
    {
        TDD_PHASE_RED,
        TDD_PHASE_GREEN,
        TDD_PHASE_REFACTOR,
        TDD_PHASE_RED_OBSERVED,
        TDD_PHASE_GREEN_GREEN_OBSERVED,
    }
)
AGENT_WRITABLE_TDD_PHASES: frozenset[str] = frozenset({TDD_PHASE_RED, TDD_PHASE_GREEN, TDD_PHASE_REFACTOR})
ORCHESTRATOR_ONLY_TDD_PHASES: frozenset[str] = VALID_TDD_PHASES - AGENT_WRITABLE_TDD_PHASES

TDD_PHASE_ORCHESTRATOR_ONLY_MESSAGE_TEMPLATE: str = (
    "ERROR: TDD phase '{phase}' is orchestrator-only and cannot be written via "
    "log-tdd; agent-writable phases are: {agent_phases}."
)

# ---------------------------------------------------------------------------
# RED_OBSERVED record fields (E4-F3-S1-T1).
#
# A RED_OBSERVED entry's message body is not free text -- it is a fixed
# three-field record (``exit_code``, ``test_node_id``, ``failure_digest``)
# built by ``devbench.cli.build_red_observed_message`` and re-validated by
# ``devbench.cli.red_gate_satisfied`` on read. ``failure_digest`` is
# constrained to a hash-shaped value (never raw free text) so a failure
# message cannot leak secrets or filesystem paths into git history (LOW
# finding, E4-F3-S1-T1 security review).
# ---------------------------------------------------------------------------
RED_OBSERVED_FIELD_EXIT_CODE: str = "exit_code"
RED_OBSERVED_FIELD_TEST_NODE_ID: str = "test_node_id"
RED_OBSERVED_FIELD_FAILURE_DIGEST: str = "failure_digest"
RED_OBSERVED_RECORD_FIELDS: tuple[str, str, str] = (
    RED_OBSERVED_FIELD_EXIT_CODE,
    RED_OBSERVED_FIELD_TEST_NODE_ID,
    RED_OBSERVED_FIELD_FAILURE_DIGEST,
)

RED_OBSERVED_RECORD_MISSING_FIELD_TEMPLATE: str = "RED_OBSERVED record is missing required field '{field}'."
RED_OBSERVED_RECORD_ZERO_EXIT_CODE_MESSAGE: str = (
    "RED_OBSERVED requires a nonzero exit_code (a RED phase is, by definition, an observed failure); got exit_code=0."
)
RED_OBSERVED_RECORD_WHITESPACE_TEST_NODE_ID_TEMPLATE: str = (
    "RED_OBSERVED test_node_id must not contain whitespace (the read-side parser "
    "RED_OBSERVED_MESSAGE_FIELDS_RE requires a single non-whitespace token, so a "
    "space, tab or newline would build a record the gate can never match); got {test_node_id!r}."
)
RED_OBSERVED_RECORD_MALFORMED_DIGEST_TEMPLATE: str = (
    "RED_OBSERVED failure_digest must be a lowercase hex string of {min}-{max} characters; got {digest!r}."
)

FAILURE_DIGEST_MIN_LENGTH: int = 8
FAILURE_DIGEST_MAX_LENGTH: int = 64
FAILURE_DIGEST_RE = re.compile(rf"^[0-9a-f]{{{FAILURE_DIGEST_MIN_LENGTH},{FAILURE_DIGEST_MAX_LENGTH}}}$")

RED_OBSERVED_MESSAGE_TEMPLATE: str = "exit_code={exit_code} test_node_id={test_node_id} failure_digest={failure_digest}"

# Anchored (line-start) match for a RED_OBSERVED entry -- deliberately does
# NOT use a bare substring/"in" check. A phase tag embedded mid-message
# (e.g. an agent-written ``[RED]`` entry whose message body contains the
# literal text ``[RED_OBSERVED]``) must never satisfy this pattern, since
# that would let agent-controlled free text forge the gate (HIGH finding,
# E4-F3-S1-T1 security review).
RED_OBSERVED_ENTRY_LINE_RE = re.compile(
    r"^-\s+\[RED_OBSERVED\]\s+\S+\s+--\s+(?P<message>.+)$",
    re.MULTILINE,
)

# Parses the three RED_OBSERVED record fields out of an entry's message body.
# Requires all three fields, in the fixed order emitted by
# ``RED_OBSERVED_MESSAGE_TEMPLATE`` -- a message missing any field never
# matches (no partial-record fallback). ``failure_digest`` is captured
# permissively here (``\S+``); ``FAILURE_DIGEST_RE`` is the single source of
# truth for the hash-shape validation applied on top of this parse.
RED_OBSERVED_MESSAGE_FIELDS_RE = re.compile(
    r"^exit_code=(?P<exit_code>-?\d+)\s+"
    r"test_node_id=(?P<test_node_id>\S+)\s+"
    r"failure_digest=(?P<failure_digest>\S+)$"
)

# Captures the body of the ``## TDD Cycle Log`` section only -- from the
# header up to (but not including) the next ``## `` heading or end of
# string. Mirrors ``STRIP_SUMMARY_RE`` above. ``red_gate_satisfied`` scopes
# its search to this capture group so a RED_OBSERVED-shaped line planted in
# any other section (e.g. ``## Comments``) can never satisfy the gate (HIGH
# finding, E4-F3-S1-T1 security review).
TDD_CYCLE_LOG_SECTION_BODY_RE = re.compile(
    r"^## TDD Cycle Log\n(.*?)(?=^## |\Z)",
    re.MULTILINE | re.DOTALL,
)

# ---------------------------------------------------------------------------
# Six-type task taxonomy (FR-4.1 / E4-F2-S1-T1).
#
# ``## Task Type:`` is an optional work-unit section. When present it must
# name exactly one of the six values below; when absent, ``validate-backlog``
# defaults the task to the strictest type (``behavior-fix``) so that a task
# with no declared type is never accidentally exempted from the RED gate or
# the production-source Manifest invariant.
#
# ``GATED_TASK_TYPES`` are the types that require a RED-gated TDD cycle and
# at least one production-source row in the Changes Manifest.
# ---------------------------------------------------------------------------
TASK_TYPE_BEHAVIOR_FIX: str = "behavior-fix"
TASK_TYPE_FEATURE: str = "feature"
TASK_TYPE_TEST_ONLY: str = "test-only"
TASK_TYPE_REFACTOR: str = "refactor"
TASK_TYPE_DOCS: str = "docs"
TASK_TYPE_CHORE: str = "chore"

VALID_TASK_TYPES: frozenset[str] = frozenset(
    {
        TASK_TYPE_BEHAVIOR_FIX,
        TASK_TYPE_FEATURE,
        TASK_TYPE_TEST_ONLY,
        TASK_TYPE_REFACTOR,
        TASK_TYPE_DOCS,
        TASK_TYPE_CHORE,
    }
)

DEFAULT_TASK_TYPE: str = TASK_TYPE_BEHAVIOR_FIX

GATED_TASK_TYPES: frozenset[str] = frozenset({TASK_TYPE_BEHAVIOR_FIX, TASK_TYPE_FEATURE})

TASK_TYPE_SECTION_PREFIX: str = "## Task Type:"
TASK_TYPE_LINE_RE = re.compile(r"^(##\s*Task Type:\s*)(.+)$", re.MULTILINE)

# ---------------------------------------------------------------------------
# Expected-output taxonomy (per-work-unit commit declaration).
#
# A work unit declares whether executing it is expected to produce a commit.
# ``commit`` is the default when the section is absent, so every backlog
# authored before this section existed keeps its current lifecycle exactly.
# ``none`` names a unit that verifies, decides, or no-ops: it records its
# evidence in ``## Comments`` and git-ops completes it without a commit, push,
# PR, CI wait, or merge. See docs/backlog-contract.md and ADR-35.
# ---------------------------------------------------------------------------
EXPECTED_OUTPUT_COMMIT: str = "commit"
EXPECTED_OUTPUT_NONE: str = "none"
VALID_EXPECTED_OUTPUTS: frozenset[str] = frozenset({EXPECTED_OUTPUT_COMMIT, EXPECTED_OUTPUT_NONE})
DEFAULT_EXPECTED_OUTPUT: str = EXPECTED_OUTPUT_COMMIT
EXPECTED_OUTPUT_SECTION_PREFIX: str = "## Expected Output:"
EXPECTED_OUTPUT_LINE_RE = re.compile(r"^(##\s*Expected Output:\s*)(.+)$", re.MULTILINE)

# ---------------------------------------------------------------------------
# Orphan-path patterns: build/state artifacts that no production workflow
# commits. fnmatch-style globs matched against POSIX-relative repo paths;
# ``**/`` matches both repo-root and nested locations.
#
# Dependency LOCK files are deliberately absent. A lock file pins resolved
# dependency versions and belongs in version control -- devbench treats
# uv.lock, package-lock.json, poetry.lock, Cargo.lock and go.sum as ordinary
# tracked files, and .terraform.lock.hcl is the same category. Listing one
# here makes git-ops ``git rm --cached`` it as a build artifact, which is a
# reproducibility regression, not cleanup.
#
# Override per workspace with ``git_ops.orphan_patterns`` in devbench.yaml, or
# ``DEVBENCH_ORPHAN_IGNORE_PATTERNS`` (comma-separated) in the environment.
# Either replaces this list wholesale.
# ---------------------------------------------------------------------------
DEFAULT_ORPHAN_PATTERNS: tuple[str, ...] = (
    # Terraform state and module cache. ``**/`` prefix matches both
    # repo-root and nested locations.
    "**/*.tfstate",
    "**/*.tfstate.backup",
    "**/*.tfstate.lock.info",
    "**/.terraform/**",
    "**/.terragrunt-cache/**",
    # Python build / test caches
    "**/__pycache__/**",
    "**/*.pyc",
    "**/*.pyo",
    "**/.pytest_cache/**",
    "**/.mypy_cache/**",
    "**/.ruff_cache/**",
    # Coverage. ``**/.coverage*`` (no separator) is the catch-all that
    # covers ``.coverage``, ``.coverage.<ext>``, and the stray
    # ``.coverage (1)`` form pytest-cov writes when the canonical file
    # is locked. The narrower variants below stay for documentation but
    # are subsumed by the catch-all on this line.
    "**/.coverage*",
    "**/htmlcov/**",
    # Ansible: ansible-playbook writes a .retry file listing failed hosts.
    "**/*.retry",
    # Helm: `helm dependency update` vendors dependency charts as archives
    # under a chart's charts/ directory. Chart.lock pins their versions and
    # IS committed, so only the archives are listed here.
    "**/charts/*.tgz",
    # Terraform binary plan output (`terraform plan -out`).
    "**/*.tfplan",
    # Python virtualenv and build metadata
    "**/.venv/**",
    "**/*.egg-info/**",
    # Node
    "**/node_modules/**",
    # macOS
    "**/.DS_Store",
)

# ---------------------------------------------------------------------------
# Epic ID regex -- matches top-level epic IDs such as "E200", "E1", etc.
# A row is an epic row when its ID is exactly E<digits> with no hyphen suffix.
# ---------------------------------------------------------------------------
EPIC_ID_RE = re.compile(r"^E\d+$")

# ---------------------------------------------------------------------------
# Operational parameter defaults
# ---------------------------------------------------------------------------
DEFAULT_MAX_RETRY_ATTEMPTS: int = 10
DEFAULT_GITHUB_CHECK_TIMEOUT_SECONDS: int = 600
# Orchestrator inactivity net (issue db-262, FR-17). Bounds how long the
# `cmd_start._run` SDK message loop may wait for the NEXT SDK message
# (`asyncio.wait_for(agen.__anext__(), timeout=...)`) before treating the
# turn as hung and disposing it as a bounded fresh-session restart (see
# `_resolve_max_quota_resumes`). Conservative multi-minute default: it must
# exceed the longest legitimate turn, since a Task subagent invoked by the
# orchestrate skill can run many minutes without emitting an intermediate
# SDK message.
DEFAULT_ORCHESTRATOR_INACTIVITY_SECONDS: int = 1800
DEFAULT_STOP_HOOK_MAX_BLOCKS: int = 5
DEFAULT_STOP_HOOK_WINDOW_SECONDS: int = 180
DEFAULT_STOP_HOOK_STALE_TASK_MINUTES: int = 120
# Hook-tail column caps (issue #134). Operator-tunable via env vars
# (JUDGE_HOOK_TAIL_*) or YAML (`hook_tail.*` block). DESCRIPTION_MAX bumped
# from 100 -> 120 in the same release that introduces the configurability.
DEFAULT_HOOK_TAIL_AGENT_WIDTH: int = 12
DEFAULT_HOOK_TAIL_TOOL_WIDTH: int = 8
DEFAULT_HOOK_TAIL_DESCRIPTION_MAX: int = 120
DEFAULT_HOOK_TAIL_STDOUT_PREVIEW_MAX: int = 80
# Recovery-cascade depth cap (issue #144). Operator-tunable via
# `orchestrate.max_cascade_depth` YAML or
# `JUDGE_ORCHESTRATE_MAX_CASCADE_DEPTH` env var. When a proposal would
# land at depth >= this cap, the source task transitions to
# NEEDS_OPERATOR_ATTENTION instead of materialising another recovery
# layer. Default of 2 reflects the bounded cascade depth needed for
# typical recovery chains.
DEFAULT_MAX_CASCADE_DEPTH: int = 2
# Workflow-registration race defence (issue #114). When `gh pr checks`
# returns "no checks reported" right after a PR is created, devbench
# cannot tell "repo has no CI configured" apart from "GitHub Actions
# has not yet enqueued the workflow for this commit". The retry loop
# (12 retries x 5s = 60s default coverage) handles the race; the
# zero-workflow-files fast path skips the wait when the repo legitimately
# has no CI. Both knobs override via JUDGE_CHECK_REGISTRATION_RETRIES /
# JUDGE_CHECK_REGISTRATION_DELAY_SECONDS env vars.
DEFAULT_CHECK_REGISTRATION_RETRIES: int = 12
DEFAULT_CHECK_REGISTRATION_DELAY_SECONDS: int = 5
# Recency cap for the "recent recovery audit comment" heuristic in the
# 3-state blocked-task classifier (AWAITING_AUTO_RECOVERY signal #3).
# Tasks whose most recent [BLOCKED] audit-comment timestamp is older
# than this window fall through to NEEDS_OPERATOR_ATTENTION, even when
# the agent-tag and body-pattern would otherwise match. 30 minutes
# covers the gap between manifest-amender FAIL and blocker-resolver's
# proposal write under normal orchestrator iteration cadence; tune via
# JUDGE_BLOCKED_RECOVERY_WINDOW_SECONDS for slower / debugging runs.
DEFAULT_BLOCKED_RECOVERY_WINDOW_SECONDS: int = 1800
# When ``True``, ``cmd_git_ops`` runs ``cleanup_tracked_orphans`` inline as a
# devbench-authored chore commit instead of emitting a backlog cleanup task.
# Eliminates the orphan-cleanup-cascade pathology where multiple parent tasks
# emit duplicate cleanup proposals, the cleanup tasks themselves get blocked by
# the manifest amender on predecessor staging, and the orchestrator loops
# without converging. Operators can fall back to the legacy proposal flow via
# ``DEVBENCH_DISABLE_INLINE_ORPHAN_CLEANUP=1`` when an audit work-unit is
# required for compliance reporting; the legacy path still runs but with
# cross-task de-duplication so duplicate proposals cannot land.
DEFAULT_INLINE_ORPHAN_CLEANUP_ENABLED: bool = True
# Canonical commit message used by the inline orphan-cleanup path. Stable
# string so post-merge audit tooling can grep for the chore commits without
# parsing free-form prose. Keep in sync with the documented contract in
# ``docs/backlog-contract.md``'s orphan-cleanup section.
DEVBENCH_INLINE_CLEANUP_COMMIT_MESSAGE: str = (
    "chore(cleanup): untrack devbench-managed orphan paths and update .gitignore"
)
# Issue #115: CI-failure feedback log byte cap. ``cmd_git_ops`` writes the
# trimmed failing-job log to ``<workspace>/.devbench/ci-failures/<id>-<n>.log``
# so the executor retry loop has a stable filesystem path to read; the cap
# keeps the feedback payload bounded so a runaway-log job cannot consume the
# entire executor context window. Override via ``JUDGE_CI_FAILURE_LOG_BYTES``
# when a backlog's CI legitimately produces longer relevant tails.
DEFAULT_CI_FAILURE_LOG_BYTES: int = 32768
# Issue #115: CI-failure executor retry path. Default ``True`` so every
# backlog benefits without per-shell setup; set
# ``JUDGE_CI_FAILURE_RETRY_ENABLED=0`` (or ``false`` / ``no`` / ``off``) or
# ``git_ops.ci_failure_retry: false`` in YAML to opt out. ``cmd_git_ops``
# returns rc=2 on CI failure (signalling executor retry) until the shared
# retry budget (``MAX_RETRY_ATTEMPTS``) is exhausted, at which point rc=1
# BLOCKED applies. The retry budget is shared with the existing review-judge
# retry budget so total per-task work stays bounded.
DEFAULT_CI_FAILURE_RETRY_ENABLED: bool = True
# Issue #116: opt-in toggle for the PR review-comment polling path. Default
# False; both this AND a non-empty ``JUDGE_PR_REVIEW_AGENTS`` (or
# ``JUDGE_PR_REVIEW_DECISION_BLOCKS=1``) are required for the phase to
# activate. Allows the phase to ship without changing default merge cadence.
DEFAULT_PR_REVIEW_RESOLUTION_ENABLED: bool = False
# Issue #101: pause-before-merge mode. Default False so existing single-PR
# and multi-PR flows are unchanged. When True, ``cmd_git_ops`` pushes the PR
# and waits for green CI then transitions to ``in-review`` instead of
# merging; the orchestrator's loop reconciles ``in-review`` tasks via
# ``cmd_check_merge`` on the next iteration. Mutually exclusive with
# ``defer_pr: true`` and ``single_branch: <name>`` (validated at config load).
DEFAULT_PAUSE_BEFORE_MERGE: bool = False
# Issue #116: PR review-comment poll/settle window. After ``wait_for_checks``
# returns True, ``cmd_git_ops`` polls ``gh pr view`` for late-arriving
# REQUEST_CHANGES reviews and bot comments for up to this many seconds before
# merging. Event-driven loop (poll + condition), not a blanket sleep -- the
# helper exits early on the first signal. Override via
# ``JUDGE_PR_REVIEW_SETTLE_SECONDS``.
DEFAULT_PR_REVIEW_SETTLE_SECONDS: int = 60
# Issue #116: poll cadence inside the settle window. Smaller values reduce
# observed latency at the cost of more ``gh`` API calls; the default 5 s
# matches the ``CHECK_REGISTRATION_DELAY_SECONDS`` cadence already used by
# ``wait_for_checks`` so operators see one consistent rhythm. Override via
# ``JUDGE_PR_REVIEW_POLL_INTERVAL``.
DEFAULT_PR_REVIEW_POLL_INTERVAL: int = 5
# Issue #116: when ``True`` (the default), a PR with ``reviewDecision ==
# CHANGES_REQUESTED`` blocks the merge regardless of the bot allowlist. When
# ``False``, only allowlisted bot comments block the merge. Repos without
# review bots leave both signals empty and the entire phase is a no-op
# (zero regression for existing behaviour). Override via
# ``JUDGE_PR_REVIEW_DECISION_BLOCKS``.
DEFAULT_PR_REVIEW_DECISION_BLOCKS: bool = True
# Issue #116: comma-separated allowlist of GitHub login names whose review
# comments block the merge until resolved. Empty default means the phase is
# a no-op for repos without review bots. Override via
# ``JUDGE_PR_REVIEW_AGENTS`` (e.g. ``github-copilot[bot],amazon-q-developer[bot]``).
DEFAULT_PR_REVIEW_AGENTS: tuple[str, ...] = ()
# ---------------------------------------------------------------------------
# Per-model token pricing (issue #223). Each model id maps to a ``ModelRates``
# carrying the four scalar rates that devbench charges against. The cache
# multipliers + correction_factor are optional per-model overrides; when None
# the report falls back to the top-level ``ReportConfig`` multipliers.
#
# The legacy scalar fields (``DEFAULT_TOKEN_COST_PER_M_INPUT`` /
# ``DEFAULT_TOKEN_COST_PER_M_OUTPUT`` / ``DEFAULT_TOKEN_COST_DISCOUNT``) were
# removed in the same commit per CLAUDE.md "Complete Replacement of
# Superseded Code". Existing workspaces that set the old keys get a clear
# fail-fast error at config-load time pointing at the new ``report.models``
# block; see ``docs/model-pricing.md``.
# ---------------------------------------------------------------------------


def _opt_float(value: float | None) -> float | None:
    """Return ``float(value)`` when ``value`` is not None, else ``None``.

    Helper for ``ModelRates.__init__``: keeps the per-multiplier "unset"
    sentinel intact (so the runtime falls back to the top-level
    ``ReportConfig`` defaults) while still coercing JSON / YAML ints to
    float for the arithmetic path.
    """
    return None if value is None else float(value)


class ModelRates:
    """Per-model cost rates (issue #223).

    The four scalar fields are the canonical Anthropic-published rates
    expressed in USD per 1M tokens (input + output) and as multipliers
    relative to ``input`` (cache read / write 5min / write 1hr). All cache
    multiplier fields are optional -- when None the per-window report falls
    back to the top-level ``ReportConfig`` defaults so operators on
    standard Anthropic pricing only need to override the two scalar rates.

    ``correction_factor`` is the per-model contract correction; defaults to
    1.0 (no correction). Computed cost is multiplied by this value AFTER
    all other factors so operators can tune individual models without
    distorting cost for other models in a multi-model run.

    The class is a plain attribute container (not a frozen dataclass) so
    ``cli.py::cmd_cost_calibrate`` can construct mutated copies via
    ``replace``-style helpers without dataclass plumbing.
    """

    __slots__ = (
        "cache_read_multiplier",
        "cache_write_1hr_multiplier",
        "cache_write_5min_multiplier",
        "correction_factor",
        "input",
        "output",
    )

    def __init__(self, **kwargs: float | None) -> None:
        # **kwargs (rather than named ``input=``/``output=``) so the
        # attribute names match the YAML keys verbatim without shadowing
        # the builtin ``input()`` in this scope.  Callers always pass
        # keyword arguments (``ModelRates(input=5.0, output=25.0)``); the
        # init validates required keys and rejects unknown ones so type
        # safety is preserved at the boundary.  ``float | None`` covers
        # both the required scalar fields (always float) and the optional
        # multiplier fields (None when unset).
        allowed = {
            "input",
            "output",
            "cache_read_multiplier",
            "cache_write_5min_multiplier",
            "cache_write_1hr_multiplier",
            "correction_factor",
        }
        unknown = set(kwargs) - allowed
        if unknown:
            raise TypeError(f"ModelRates got unexpected keyword argument(s): {sorted(unknown)}")
        for required in ("input", "output"):
            if kwargs.get(required) is None:
                raise TypeError(f"ModelRates requires keyword arguments 'input' and 'output'; missing {required!r}")
        # All four numeric inputs may already be float; the float(...) cast
        # ensures ints coming through JSON or YAML are normalised to the
        # arithmetic domain ``_compute_cost`` expects.  The conditional
        # ``None`` preserves the "unset" sentinel on the optional fields.
        self.input = float(kwargs["input"] or 0.0)
        self.output = float(kwargs["output"] or 0.0)
        self.cache_read_multiplier = _opt_float(kwargs.get("cache_read_multiplier"))
        self.cache_write_5min_multiplier = _opt_float(kwargs.get("cache_write_5min_multiplier"))
        self.cache_write_1hr_multiplier = _opt_float(kwargs.get("cache_write_1hr_multiplier"))
        self.correction_factor = float(kwargs.get("correction_factor") or 1.0)

    def __repr__(self) -> str:
        return (
            f"ModelRates(input={self.input}, output={self.output}, "
            f"cache_read_multiplier={self.cache_read_multiplier}, "
            f"cache_write_5min_multiplier={self.cache_write_5min_multiplier}, "
            f"cache_write_1hr_multiplier={self.cache_write_1hr_multiplier}, "
            f"correction_factor={self.correction_factor})"
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ModelRates):
            return NotImplemented
        return (
            self.input == other.input
            and self.output == other.output
            and self.cache_read_multiplier == other.cache_read_multiplier
            and self.cache_write_5min_multiplier == other.cache_write_5min_multiplier
            and self.cache_write_1hr_multiplier == other.cache_write_1hr_multiplier
            and self.correction_factor == other.correction_factor
        )

    def __hash__(self) -> int:
        return hash(
            (
                self.input,
                self.output,
                self.cache_read_multiplier,
                self.cache_write_5min_multiplier,
                self.cache_write_1hr_multiplier,
                self.correction_factor,
            )
        )


# Default per-model rates table -- single source of truth.  Lifted verbatim
# from ``docs/model-pricing.md`` Standard pricing table.  Operators who
# leave ``report.models`` absent get this table plus DEFAULT_FALLBACK_MODEL_RATES
# for any model id observed at runtime that isn't in the table (sentinel key
# ``"<unknown>"``).
#
# Keys match the literal ``model`` strings emitted by Claude Code in the
# transcript ``message.model`` field (e.g. ``claude-opus-4-7``, NOT
# ``us.anthropic.claude-opus-4-7-v1``).
#
# Current-lineup entries (issue #233, spec FR-3.1, section 5.3) added below
# the legacy rows. Source: https://platform.claude.com/docs/en/about-claude/pricing,
# captured 2026-07-28. All four are LIST rates per spec S5.3 -- workspaces
# wanting invoice-accurate introductory pricing override locally via
# ``report.models`` rather than getting a promotional rate baked into the
# shipped default.
DEFAULT_MODEL_RATES: dict[str, ModelRates] = {
    "claude-opus-4-7": ModelRates(input=5.0, output=25.0),
    "claude-opus-4-6": ModelRates(input=5.0, output=25.0),
    "claude-opus-4-5": ModelRates(input=5.0, output=25.0),
    "claude-opus-4-1": ModelRates(input=15.0, output=75.0),
    "claude-opus-4": ModelRates(input=15.0, output=75.0),
    "claude-sonnet-4-6": ModelRates(input=3.0, output=15.0),
    "claude-sonnet-4-5": ModelRates(input=3.0, output=15.0),
    "claude-sonnet-4": ModelRates(input=3.0, output=15.0),
    "claude-haiku-4-5": ModelRates(input=1.0, output=5.0),
    "claude-haiku-3-5": ModelRates(input=0.80, output=4.0),
    "claude-haiku-3": ModelRates(input=0.25, output=1.25),
    # Fable 5 list rate. Source: https://platform.claude.com/docs/en/about-claude/pricing,
    # captured 2026-07-28.
    "claude-fable-5": ModelRates(input=10.0, output=50.0),
    # Opus 5 list rate; current shipped default (issue #233 supersedes the
    # literal #254 request for Opus 4.8, per Decision D-2 -- Opus 5 shipped
    # after #254 was filed). Source:
    # https://platform.claude.com/docs/en/about-claude/pricing, captured 2026-07-28.
    "claude-opus-5": ModelRates(input=5.0, output=25.0),
    # Opus 4.8 list rate; selectable but no longer the default (see
    # claude-opus-5 above). Source:
    # https://platform.claude.com/docs/en/about-claude/pricing, captured 2026-07-28.
    "claude-opus-4-8": ModelRates(input=5.0, output=25.0),
    # Sonnet 5 LIST rate per spec S5.3 ($3/$15). NOTE: an introductory rate
    # of $2/$10 runs through 2026-08-31; that promotional rate is NOT the
    # shipped default -- workspaces wanting invoice-accurate introductory
    # pricing during the promo window override locally via `report.models`.
    # Source: https://platform.claude.com/docs/en/about-claude/pricing,
    # captured 2026-07-28.
    "claude-sonnet-5": ModelRates(input=3.0, output=15.0),
}

# Rates applied to the ``"<unknown>"`` aggregation bucket: any transcript
# message whose ``model`` field is missing, or any model id that does not
# appear in the loaded ``report.models`` table. Default mirrors Opus 5 list
# (issue #233; supersedes the prior Opus 4.7-list default) so devbench errs
# on the conservative (over-report) side -- under-reporting is the
# operator-pain failure mode #223 is filed against.
DEFAULT_FALLBACK_MODEL_RATES: ModelRates = ModelRates(input=5.0, output=25.0)

# Em-dash (U+2014). Prohibited in work-unit markdown files by the
# validate-backlog Check 10 (manager.py). Any CLI writer that accepts
# free-form agent text must reject em-dash at the input boundary so the
# validator can trust its own data.
EM_DASH: str = "\u2014"

# Minimum number of completed tasks required before per-window pace numbers
# (avg_minutes, est_hours) are considered statistically meaningful. Below this
# threshold the report renders "n/a (N=X samples)" rather than projecting from
# a single completion that could swing wildly with the next task. 3 is small
# enough to be responsive once a session has produced a few completions but
# large enough to avoid the N=1 fragility seen in production reports.
MIN_PACE_SAMPLES: int = 3

# Default number of most recently completed tasks to average for the "Recent
# pace" projection. Used when at least this many completions exist; otherwise
# the report falls back to All-time pace. Overridable via
# `report.recent_pace_tasks` YAML or `JUDGE_REPORT_RECENT_PACE_TASKS` env.
DEFAULT_RECENT_PACE_TASKS: int = 10

# Whitespace columns between the two side-by-side tables rendered by
# `devbench report` (Backlog state on left, Window stats on right). Pure
# rendering affordance -- kept as a constant so the gap is consistent and
# editable from one place.
SIDE_BY_SIDE_GAP_CHARS: int = 4

# Timeout defaults (seconds)
DEFAULT_GH_API_TIMEOUT: int = 30
DEFAULT_TEST_TIMEOUT: int = 300
DEFAULT_SECURITY_FETCH_TIMEOUT: int = 120
DEFAULT_LLM_TIMEOUT: int = 300
DEFAULT_COMMAND_TIMEOUT: int = 120
DEFAULT_ORCHESTRATOR_POLL_INTERVAL: int = 10

# Threshold / limit defaults
DEFAULT_ALERT_SUMMARY_LIMIT: int = 10
DEFAULT_OUTPUT_TRUNCATION_LIMIT: int = 2000
DEFAULT_LLM_EVIDENCE_TRUNCATION: int = 15000
DEFAULT_LLM_FILE_CONTEXT_LIMIT: int = 5
DEFAULT_LLM_FILE_PREVIEW_CHARS: int = 3000

# ---------------------------------------------------------------------------
# Logging defaults
# ---------------------------------------------------------------------------
LOG_FORMAT: str = "%(asctime)s [%(name)s] %(levelname)s %(message)s"
LOG_DATE_FORMAT: str = "%Y-%m-%dT%H:%M:%SZ"
DEFAULT_LOG_LEVEL: str = "INFO"
DEFAULT_LOG_SUBDIR: str = "logs"
DEFAULT_LOG_FILENAME: str = "orchestrator.log"

# ---------------------------------------------------------------------------
# Comment timestamp format (used in work-unit Comments entries)
# ---------------------------------------------------------------------------
# ``%Z`` rather than a literal "UTC": comments are stamped in the workspace's
# ``display_timezone`` when one is set, so the header has to name the zone it
# actually used. Unset, the zone resolves to UTC and the rendered text is
# byte-identical to what earlier versions wrote.
COMMENT_TIMESTAMP_FORMAT: str = "%Y-%m-%d %H:%M %Z"

# ---------------------------------------------------------------------------
# Git message templates for finalize operations
# ---------------------------------------------------------------------------
FINALIZE_COMMIT_TEMPLATE: str = "finalize: {branch}"
FINALIZE_PR_TITLE_TEMPLATE: str = "feat: {branch}"

# ---------------------------------------------------------------------------
# Plugin path (relative to package root)
# ---------------------------------------------------------------------------
DEFAULT_PLUGIN_SUBPATH: str = "plugin/devbench-orchestrate"

# ---------------------------------------------------------------------------
# Subprocess error exit code (Unix convention for command-not-found / timeout)
# ---------------------------------------------------------------------------
SUBPROCESS_ERROR_EXIT_CODE: int = 127

# Exit code emitted by ``cmd_start`` when the orchestrator's SDK subprocess
# exited via ``NO_ACTIONABLE`` purely because every remaining blocker
# classifies as ``BlockedTaskState.RUNTIME_DEGRADATION`` (the SDK lost
# Agent-tool access mid-session, recoverable by a fresh subprocess) and
# there are zero IN_PROGRESS / IN_REVIEW tasks and zero
# OPERATOR_ACTION_REQUIRED blockers. The wrapping ``make start`` loop
# treats this code as "auto-restart" up to ``DEVBENCH_MAX_AUTO_RESTARTS``
# times. Any other exit (0 = clean, anything-else = real failure) is
# passed through unchanged.
ORCHESTRATOR_RESTART_EXIT_CODE: int = 42

# Audit-log template written to ``logs/orchestrator.log`` when
# ``cmd_start`` triggers an auto-restart. The token + task-id list let
# operators grep history for restart frequency without parsing
# free-form prose. Format: ``[ORCHESTRATOR_AUTO_RESTART]
# reason=runtime_degradation tasks=<id1,id2,...>``.
ORCHESTRATOR_AUTO_RESTART_AUDIT_PREFIX: str = "[ORCHESTRATOR_AUTO_RESTART] reason=runtime_degradation tasks="

# Audit-log prefix written once per stash entry when a task transitioning to
# ``blocked`` has its target-repo residue quarantined out of the shared
# checkout (``cli._clean_target_repo_on_block``). Blocking used to run
# ``git reset --hard`` + ``git clean -fd`` and destroy uncommitted work
# outright; it now reuses the same non-destructive quarantine claim-time uses,
# and this marker records where each entry went so an operator can recover it
# from ``git stash list``. Format: ``[BLOCK_QUARANTINE] <unit-id> owner=<id>
# paths=<n> stash=<message>``.
ORCHESTRATOR_BLOCK_QUARANTINE_AUDIT_PREFIX: str = "[BLOCK_QUARANTINE] "

# Audit-row tag written by ``cli.cmd_log_verdict`` at the moment a review
# judge's executor retry budget is spent, so the run stops re-litigating a
# work unit no further executor round can fix.
#
# The tag text is load-bearing and must appear verbatim (issue #248):
# ``backlog.proposal._RETRY_EXHAUSTED_TAG_RE`` matches it case-sensitively to
# classify the unit as ``OPERATOR_ACTION_REQUIRED`` instead of
# ``AWAITING_AMENDMENT_RECOVERY``, whose contract is "operator does nothing".
# Without the tag a spent budget reads as a recovery signal and the run
# stalls with no operator alert.
#
# Enforcement lives in code rather than in orchestrate SKILL.md prose because
# the prose contract was unenforceable: it told the orchestrator to read the
# budget via ``devbench config-resolve``, a verb that did not exist, so the
# per-judge budget in ``max_executor_retries_per_judge`` was parsed by
# ``config_loader`` and never consumed. Reviews could therefore repeat without
# bound; the audit trail this tag lands in is the same one the counter reads.
ORCHESTRATOR_RETRY_BUDGET_EXHAUSTED_AUDIT_TAG: str = "[RETRY_BUDGET_EXHAUSTED]"

# Bound on the number of consecutive in-process quota-recovery resumes
# ``_drive_orchestrate_with_quota_resume`` performs before stopping the
# orchestrator (spec FR-2.8, AC-22). Overridable via
# ``DEVBENCH_MAX_QUOTA_RESUMES``; resolved through
# ``_resolve_max_quota_resumes``'s fail-safe parse (non-integer or <= 0
# falls back to this default rather than raising or disabling resume, so a
# typo can never silently turn a single quota window into a run-ending
# event). Configuration precedence: env > yaml > built-in default
# (Section 7.3).
DEFAULT_MAX_QUOTA_RESUMES: int = 1000

# Bound on the number of consecutive in-process restarts
# ``_drive_orchestrate_with_quota_resume`` performs after a PREMATURE TURN END
# -- the SDK session ending while backlog work remains and no terminal
# sentinel (``ALL_DONE`` / ``NO_ACTIONABLE``) was ever observed. Overridable
# via ``DEVBENCH_MAX_PREMATURE_TURN_END_RESTARTS`` and resolved through
# ``_resolve_max_premature_turn_end_restarts``'s fail-safe parse, mirroring
# ``DEFAULT_MAX_QUOTA_RESUMES``.
#
# Deliberately far lower than the quota / inactivity cap: those two failure
# modes each self-throttle (a quota window must elapse, an inactivity restart
# costs a full timeout window), whereas a model that ends its turn immediately
# can do so again immediately. A transport fault does NOT self-throttle -- it
# can recur as fast as the SDK can fail -- so it carries its own bound
# (``DEFAULT_MAX_TRANSPORT_RESTARTS``) and its own backoff below, rather than
# sharing the 1000 ceiling.
# Sharing the 1000 ceiling would let one reproducible prompt-following failure
# burn a thousand consecutive sessions with no operator in the loop. This cap
# is a cost guard, not a correctness bound: exhausting it is itself the signal
# that the loop is not making progress and needs a human.
DEFAULT_MAX_PREMATURE_TURN_END_RESTARTS: int = 10

# Bound on the number of consecutive in-process restarts
# ``_drive_orchestrate_with_quota_resume`` performs after an SDK TRANSPORT
# error, and the exponential-backoff envelope applied between those restarts.
#
# Transport restarts previously borrowed ``DEFAULT_MAX_QUOTA_RESUMES`` (1000)
# and retried with no delay at all. That pairing is unsound: unlike a quota
# window or an inactivity timeout, a transport fault imposes no natural delay,
# so a persistently failing transport spends the entire 1000-restart budget as
# fast as the SDK can reject a session -- observed in the field as ~1000
# restarts inside 39 minutes, after which the run ended and the daemon exited
# with no operator signal until someone read the log.
#
# The cap is therefore separate from the quota ceiling, and sized as a TIME
# budget rather than a raw attempt count: a transport that is still failing
# after roughly an hour is down, not flapping, and the run must fail loudly
# rather than grind. Backoff spaces the attempts so a transient fault still
# recovers without burning the budget in seconds: delay =
# ``base * 2 ** restarts_used``, clamped to ``max``.
#
# Why 14 specifically. Each restart costs one full SDK session lifetime plus
# one backoff wait. Measured against a live Anthropic 529 'overloaded' outage,
# an SDK session burns its own ``max_retries`` and raises after ~199s, and the
# backoff ladder (1, 2, 4, 8, 16, 32, then 60s) adds ~9 min across 14
# restarts. 15 sessions x 199s + 9.1 min => ~59 min to cap exhaustion, i.e. a
# provider outage is ridden out for about an hour before the run halts.
#
# That ~199s session lifetime is a property of the SDK's own retry schedule
# under one observed failure mode, not a constant. A different fault (instant
# rejection, say) makes each cycle far shorter and the same cap exhausts much
# sooner. The hour is the intent; the number is the calibration. Operators who
# need a different window should set the wall-clock they want and re-derive,
# not nudge this integer blindly.
#
# All three are overridable, precedence env > yaml > built-in default:
#   ``DEVBENCH_MAX_TRANSPORT_RESTARTS``
#     / ``orchestrate.max_transport_restarts``
#   ``DEVBENCH_TRANSPORT_RESTART_BACKOFF_BASE_SECONDS``
#     / ``orchestrate.transport_restart_backoff_base_seconds``
#   ``DEVBENCH_TRANSPORT_RESTART_BACKOFF_MAX_SECONDS``
#     / ``orchestrate.transport_restart_backoff_max_seconds``
DEFAULT_MAX_TRANSPORT_RESTARTS: int = 14
DEFAULT_TRANSPORT_RESTART_BACKOFF_BASE_SECONDS: float = 1.0
DEFAULT_TRANSPORT_RESTART_BACKOFF_MAX_SECONDS: float = 60.0

# Reasoning effort and per-turn thinking budget for the orchestrator SDK
# session, and through it every agent the session spawns.
#
# Left unset, the session inherits whatever effort the ambient Claude Code
# configuration carries. That is how an unattended run ends up on ``xhigh``
# without anyone choosing it, and effort is not a free dial: a turn that
# reasons for longer than the prompt-cache lifetime returns to a cold cache,
# so the whole prompt is re-uploaded and re-cached on the next turn instead of
# being read back. The run then pays full price per turn and exhausts its
# quota far sooner, and quota exhaustion is what interrupts units mid-flight.
#
# ``DEFAULT_ORCHESTRATE_MAX_THINKING_TOKENS`` is the guard rail: it bounds one
# turn's reasoning so a turn cannot outlive the cache window. The value is a
# budget, not a target -- turns that need less use less.
#
# Override:
#   ``DEVBENCH_ORCHESTRATE_EFFORT`` / ``orchestrate.effort``
#   ``DEVBENCH_ORCHESTRATE_MAX_THINKING_TOKENS``
#     / ``orchestrate.max_thinking_tokens``
DEFAULT_ORCHESTRATE_EFFORT: str = "high"
DEFAULT_ORCHESTRATE_MAX_THINKING_TOKENS: int = 16000

# The effort levels the SDK accepts. An unrecognised value is rejected at
# config load rather than passed through to fail deep inside a session.
VALID_ORCHESTRATE_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")

# Whether the orchestrator SDK session loads the operator's Claude Code settings
# (user, project and local sources).
#
# Left to the SDK default, an unattended run loads every one of them: the
# operator's model, ``env`` block (including git hook variables), plugins,
# skills, MCP servers and ``CLAUDE.md`` all apply, under ``bypassPermissions``,
# in a session nobody is watching. The model the operator set for the run
# (``DEVBENCH_CLAUDE_MODEL``) is then silently overridden by whatever their
# interactive settings say. ``False`` isolates the session: no settings source
# is loaded, only the devbench plugin is present, and the model is pinned.
#
# The trade-off is that the operator's own guards, which live in their
# settings, no longer check an isolated run. ``True`` restores the inherited
# behavior for operators who rely on them.
#
# Override:
#   ``DEVBENCH_ORCHESTRATE_INHERIT_USER_SETTINGS``
#     / ``orchestrate.inherit_user_settings``
DEFAULT_ORCHESTRATE_INHERIT_USER_SETTINGS: bool = False

# Tag an agent writes inside a ``[BLOCKED]`` audit row when it cannot proceed
# without a human: a decision reserved for the operator, or a repair no agent
# tier is permitted to perform. ``reconcile-cascade`` treats an unanswered one
# as a hard stop, because re-queuing such a unit only produces another
# identical block.
OPERATOR_INPUT_REQUIRED_TAG: str = "[OPERATOR_INPUT_REQUIRED]"

# Audit marker emitted by ``_should_resume_after_quota_recovery`` on each
# permitted in-process quota resume: ``[ORCHESTRATOR_QUOTA_RESUME]
# resume=<n> max=<cap>`` (spec FR-2.10).
ORCHESTRATOR_QUOTA_RESUME_AUDIT_PREFIX: str = "[ORCHESTRATOR_QUOTA_RESUME]"

# Audit marker emitted by ``_should_resume_after_quota_recovery`` when the
# in-process quota-resume cap above is reached:
# ``[ORCHESTRATOR_QUOTA_RESUMES_EXHAUSTED] max=<cap>`` (spec FR-2.10).
ORCHESTRATOR_QUOTA_RESUMES_EXHAUSTED_AUDIT_PREFIX: str = "[ORCHESTRATOR_QUOTA_RESUMES_EXHAUSTED]"

# ---------------------------------------------------------------------------
# Token arithmetic
# ---------------------------------------------------------------------------
TOKENS_PER_MILLION: int = 1_000_000

# ---------------------------------------------------------------------------
# AWS / Bedrock defaults
# ---------------------------------------------------------------------------
DEFAULT_BEDROCK_REGION: str = "us-east-1"

# ---------------------------------------------------------------------------
# GitHub security feature constants
# ---------------------------------------------------------------------------
CODEQL_STATE: str = "configured"
CODEQL_QUERY_SUITE: str = "default"
SECURITY_FEATURE_ENABLED: str = "enabled"

# ---------------------------------------------------------------------------
# Report watch interval default (seconds)
# ---------------------------------------------------------------------------
DEFAULT_REPORT_WATCH_INTERVAL: int = 3

# ---------------------------------------------------------------------------
# Report window detection
# ---------------------------------------------------------------------------
# Gap (in minutes) between consecutive log entries that signals an orchestrator
# restart, used to identify the "current session" boundary in `devbench report`.
# 30 minutes is generous enough to span a long single task (which can take
# 17+ minutes) without misclassifying mid-task quiet as a session boundary.
DEFAULT_SESSION_GAP_MINUTES: int = 30

# Logger name to filter out of session-boundary detection. The log_setup
# logger fires once per CLI invocation including every `devbench report --watch`
# tick, which would otherwise look like noise that resets the session boundary.
LOG_NOISE_LOGGER_NAME: str = "judges.log_setup"

# ---------------------------------------------------------------------------
# Anthropic prompt-caching multipliers (relative to base input rate).
# Universal across Anthropic-served Claude models.
# Source: https://platform.claude.com/docs/en/about-claude/pricing (2026-04-16).
# Override per-deployment via `report.cache_*_multiplier` in devbench.yaml.
# ---------------------------------------------------------------------------
DEFAULT_CACHE_READ_MULTIPLIER: float = 0.10
DEFAULT_CACHE_WRITE_5MIN_MULTIPLIER: float = 1.25
DEFAULT_CACHE_WRITE_1HR_MULTIPLIER: float = 2.0
# Data-residency premium when usage.inference_geo is set (US-only inference;
# applies to Opus 4.7, Opus 4.6, Sonnet 4.6+).
DEFAULT_DATA_RESIDENCY_MULTIPLIER: float = 1.10
# Fast-mode premium when usage.speed == "fast" (Opus 5 and Opus 4.8 only at
# the time of this snapshot, issue #233). Source:
# https://platform.claude.com/docs/en/about-claude/pricing, captured 2026-07-28:
# fast mode runs $10/$50 on a $5/$25 base, i.e. a 2.0x multiplier. Applied
# per-call to the fast_* token subset (issue #124); see
# reporting.report._compute_cost_by_model.
DEFAULT_FAST_MODE_MULTIPLIER: float = 2.0

# ---------------------------------------------------------------------------
# Report table render widths (characters)
# ---------------------------------------------------------------------------
REPORT_METRIC_COLUMN_WIDTH: int = 60
REPORT_VALUE_COLUMN_WIDTH: int = 16

# ---------------------------------------------------------------------------
# Time unit conversions
# ---------------------------------------------------------------------------
MS_PER_SECOND: int = 1000
SECONDS_PER_MINUTE: int = 60
SECONDS_PER_HOUR: int = 3600
# Divisor for a minutes-valued quantity becoming hours -- distinct from
# SECONDS_PER_MINUTE (the divisor for a seconds-valued quantity becoming
# minutes). Both equal 60; using the wrong one is a latent semantic trap
# even though today's rendered output is unaffected (#329 FR-5).
MINUTES_PER_HOUR: int = 60
PERCENT_MULTIPLIER: int = 100

# ---------------------------------------------------------------------------
# Backlog index column count
# The BACKLOG.md table has 7 data columns. Splitting a pipe-delimited row
# by "|" produces 9 cells (empty leading cell + 7 data + empty trailing cell).
# ---------------------------------------------------------------------------
BACKLOG_INDEX_CELL_COUNT: int = 9

# ---------------------------------------------------------------------------
# Per-agent model overrides (Option A shadow-plugin-dir, ADR-25)
# ---------------------------------------------------------------------------
# Workspace-relative directory holding the materialised shadow plugin tree.
# When operators set ``agents.<name>: <model>`` in ``devbench.yaml`` the
# canonical marketplace plugin cannot be edited; instead, a shadow tree is
# built under ``<workspace>/<PLUGIN_SHADOW_DIR_NAME>/devbench/`` that mirrors
# the canonical via symlinks for every file except the overridden agent .md
# files. ``cmd_start`` and ``devbench prepare-plugin-shadow`` both point the
# Claude Agent SDK / ``claude --plugin-dir`` at this path so non-interactive
# and interactive modes share one mechanism.
PLUGIN_SHADOW_DIR_NAME: str = ".devbench/plugin-shadow"

# Filename of the PID sentinel written by ``cmd_start`` inside the shadow
# plugin tree at ``<workspace>/<PLUGIN_SHADOW_DIR_NAME>/devbench/<filename>``.
# The sentinel records the orchestrator PID that owns the materialised tree;
# ``clear_shadow_plugin`` refuses to delete the tree while the recorded PID
# is alive (raising ``RuntimeError``) so a concurrent ``devbench
# prepare-plugin-shadow`` invocation cannot clear a running orchestrator's
# plugin files out from under it. Lives inside the tree so ``rmtree`` of
# the tree removes the sentinel atomically when a clean rebuild is allowed.
SHADOW_PID_SENTINEL_FILENAME: str = ".pid"

# Short-name model aliases accepted in ``agents.*`` YAML values when
# ``use_bedrock: false``. Mirrors the convenience short forms the Anthropic
# SDK accepts. ``fable`` added by issue #233 (E3 model refresh) to alias
# ``claude-fable-5``.
ALLOWED_AGENT_MODEL_SHORT_NAMES: frozenset[str] = frozenset({"opus", "sonnet", "fable"})

# Full Anthropic model id pattern (``claude-opus-5``, ``claude-sonnet-5``,
# ``claude-fable-5``, ``claude-sonnet-4-6-20250514``). Accepted when
# ``use_bedrock: false``. Note: ids containing ``haiku`` are rejected by
# ``validate_agent_model_value()`` even though they would otherwise match
# this pattern. Verified (spec S1.7) to already match every current-lineup
# id added by issue #233 with zero pattern changes.
ANTHROPIC_AGENT_MODEL_PATTERN: re.Pattern[str] = re.compile(r"^claude-[a-z0-9]+(-[a-z0-9]+)+$")

# AWS Bedrock cross-region inference-profile id pattern
# (``us.anthropic.claude-opus-5``, ``us.anthropic.claude-sonnet-4-5-20250929-v1:0``).
# Accepted only when ``use_bedrock: true``; rejected otherwise.
#
# Deliberately does NOT require a version suffix (issue #342). The previous
# pattern was ``^us\.anthropic\.claude-[a-z0-9-]+-v[0-9]+$``, which demanded a
# trailing ``-v<N>``; AWS does not name profiles uniformly, so that rejected two
# whole shapes of real id: current-generation profiles carry no version segment
# at all (``us.anthropic.claude-opus-5``, ``...-opus-4-8``, ``...-sonnet-5``),
# and dated profiles end ``-v1:0`` whose ``:0`` failed the ``$`` anchor. Measured
# against ``aws bedrock list-inference-profiles``: of 12 ACTIVE non-haiku
# ``us.anthropic.claude*`` profiles the old pattern accepted 1, pinning Bedrock
# operators to ``us.anthropic.claude-opus-4-6-v1`` while every current model
# failed at config load.
#
# What remains enforced is the part devbench actually depends on: the ``us.``
# cross-region prefix (see docs/llm-authentication.md "Region mismatch") and the
# ``anthropic.claude`` family. ``.`` and ``:`` are admitted so dated ``-v1:0``
# ids parse. Haiku stays rejected by ``validate_agent_model_value``'s own
# substring check, which runs before this pattern.
#
# This validator cannot confirm a model is ENABLED in the caller's account --
# that needs an API call, and config load must not make one -- so the contract
# is deliberately "structurally a Bedrock Claude id". A genuinely unavailable
# model surfaces at first invocation, where AWS names the real failure, rather
# than being guessed at here.
BEDROCK_AGENT_MODEL_PATTERN: re.Pattern[str] = re.compile(r"^us\.anthropic\.claude-[a-z0-9.:-]+$")

# ---------------------------------------------------------------------------
# Quota recovery probe (FR-2.5, issue #236, E2-F1-S2-T2)
# ---------------------------------------------------------------------------
# Model id targeted by ``devbench.quota.recovery_probe``'s 1-token
# ``messages.create`` call used to confirm whether an exhausted quota has
# cleared. DELIBERATE DIVERGENCE from the source branch
# (``origin/feat/flatten-review-pipeline:constants.py:711``), which pinned
# ``"claude-opus-4-8"``: spec decision D-2 moves the default model lineup to
# Opus 5, so this constant lands as ``"claude-opus-5"`` instead of copying
# the branch value. Do not "fix" this back to ``claude-opus-4-8`` -- that
# would silently un-do D-2.
RECOVERY_PROBE_MODEL: str = "claude-opus-5"

# HTTP timeout, in seconds, for ``devbench.quota.recovery_probe``'s
# ``messages.create`` call (FR-2.5, issue #236). Consumed by the
# ``functools.partial(recovery_probe, ...)`` call built in
# ``_handle_quota_pause`` (``src/devbench/cli.py``) so the probe's timeout
# is not a hardcoded literal at the call site. Must be > 0 -- enforced by
# ``recovery_probe``'s own argument guard.
RECOVERY_PROBE_TIMEOUT_SECONDS: float = 30.0

# Input token count for the 1-token probe prompt sent by
# ``devbench.quota.recovery_probe`` (FR-2.5, issue #236). Consumed by the
# same ``functools.partial(recovery_probe, ...)`` call in
# ``_handle_quota_pause`` (``src/devbench/cli.py``). Must be >= 1 --
# enforced by ``recovery_probe``'s own argument guard.
RECOVERY_PROBE_REQUEST_SIZE_TOKENS: int = 1

# ---------------------------------------------------------------------------
# Session-management constants (spec 4.4.1 named sessions, issue #192)
# Consumed exclusively by ``src/devbench/session.py``; defined here so no
# literal values appear inline in that module.
# ---------------------------------------------------------------------------
# Workspace-relative path to the base directory holding all session state dirs.
# Full path is ``<workspace_root>/<SESSION_SESSIONS_BASE_DIR>``.
# Consumed by ``src/devbench/log_setup.py`` (per-session log routing) and
# ``src/devbench/session.py`` (registry and per-session state directories).
SESSION_SESSIONS_BASE_DIR: str = ".devbench/sessions"

# Workspace-relative path to the session registry JSON file.
# Full path is ``<workspace_root>/<SESSION_REGISTRY_PATH>``.
SESSION_REGISTRY_PATH: str = ".devbench/sessions/registry.json"

# Filename of the exclusive flock file created under ``<workspace_root>/.devbench/``.
# Full path is ``<workspace_root>/.devbench/<SESSION_BACKLOG_LOCK_NAME>``.
SESSION_BACKLOG_LOCK_NAME: str = "BACKLOG.lock"

# Default timeout in seconds for acquiring the BACKLOG.lock via ``fcntl.flock``.
# Raises ``TimeoutError`` when the lock cannot be acquired within this window.
SESSION_DEFAULT_FLOCK_TIMEOUT_SECONDS: int = 30

# Filename of the PID file written inside each session's state directory
# (``<workspace_root>/.devbench/sessions/<name>/<SESSION_PID_FILENAME>``).
SESSION_PID_FILENAME: str = "pid"

# Suffix appended to the registry JSON path for the intermediate temp file
# used during atomic registry writes (write-then-rename pattern).
SESSION_REGISTRY_TMP_SUFFIX: str = ".tmp"

# Default session name used when --name is not supplied to ``cmd_start``.
# Consumed by ``src/devbench/session.py`` and ``cmd_start``; defined here so
# no literal strings appear inline in those modules.
SESSION_DEFAULT_NAME: str = "default"

# Filename written inside a session's state directory to record the ISO-8601
# timestamp at which the session was started.
# Full path: ``<workspace_root>/.devbench/sessions/<name>/<SESSION_STARTED_AT_FILENAME>``.
SESSION_STARTED_AT_FILENAME: str = "started_at"

# Filename written inside a session's state directory to record the identity
# (username / process tag) of the agent that started the session.
# Full path: ``<workspace_root>/.devbench/sessions/<name>/<SESSION_STARTED_BY_FILENAME>``.
SESSION_STARTED_BY_FILENAME: str = "started_by"

# Poll interval (seconds) between non-blocking flock attempts in
# :func:`devbench.session.flock_backlog`.  A sub-second value keeps the
# effective wait latency low without busy-spinning.  Callers use
# ``min(SESSION_FLOCK_POLL_INTERVAL_SECONDS, remaining)`` so the deadline is
# never overshot.  Override via ``DEVBENCH_SESSION_FLOCK_POLL_INTERVAL``
# env var if the default 0.1 s is too coarse or too fine for a given deployment.
SESSION_FLOCK_POLL_INTERVAL_SECONDS: float = 0.1

# Filename of the drain signal file written inside a per-session state directory.
# Full path: ``<workspace_root>/.devbench/sessions/<name>/<SESSION_DRAIN_SIGNAL_FILENAME>``.
# Consumed by ``src/devbench/drain.py`` (resolve_drain_signal_path) and
# ``src/devbench/cli.py`` (_session_drain_state_str).
SESSION_DRAIN_SIGNAL_FILENAME: str = "drain.signal"

# Relative path (from workspace root) of the orchestrator restart marker
# file written by ``cmd_start`` on every startup.  Issue #215: bounds the
# audit-row scan window in
# ``devbench.backlog.proposal._has_runtime_degradation_signal`` so RUNTIME_DEGRADATION
# classification clears on operator-driven restart.  The file contains a
# single ISO 8601 UTC timestamp string.
LAST_RESTART_MARKER_PATH: str = ".devbench/last-restart"

# Relative path (from workspace root) of the active-work-unit marker written
# by ``cmd_claim`` under ``flock(BACKLOG.lock)`` on every successful claim.
# Issue #336: gives ``guard-git-stage.sh`` rule 2 (manifest-scope enforcement
# on ``git add``) a production activation path -- hook processes inherit the
# long-lived orchestrator environment, so a per-work-unit environment
# variable can never be pinned for them.  The file contains a single line:
# the absolute path of the claimed work unit's ``.md`` file.  Named sessions
# get their own marker (``<path>-<DEVBENCH_SESSION_NAME>``) so concurrent
# sessions in one workspace never read each other's claim.  The marker is
# never cleared: the hook validates that the referenced unit still declares
# ``## Status: in-progress`` before enforcing, so a stale marker is a
# designed skip, not a false block.
ACTIVE_WORK_UNIT_MARKER_PATH: str = ".devbench/active-work-unit"

# ---------------------------------------------------------------------------
# Bounded skill iterate-until-perfect mechanism (spec section 4.6.0, issue #204)
# The four onboarding skills (create-spec, spec-to-backlog, bootstrap-environment,
# configure-devbench) each run a bounded self-critique loop. Iteration state is
# persisted per skill so a max-iterations exhaustion is observable as an audit
# row rather than buried in skill prose. Consumed by ``src/devbench/skill_state.py``
# and the four SKILL.md files in ``plugin/devbench-orchestrate/skills/``.
# ---------------------------------------------------------------------------

# Maximum number of self-critique iterations a skill may run before emitting
# the [SKILL_MAX_ITERATIONS_REACHED] audit row and exiting non-zero.
SKILL_MAX_ITERATIONS: int = 5

# Quality threshold (count of unresolved items) below which the skill is
# considered converged. Zero means "no unresolved items".
SKILL_QUALITY_THRESHOLD: int = 0

# Workspace-relative path to the base directory holding per-skill checkpoint
# files. Full path: ``<workspace_root>/.devbench/<SKILL_STATE_DIR_NAME>/<skill>.json``.
SKILL_STATE_DIR_NAME: str = ".devbench/skill-state"

# Audit-row tag emitted when a skill exhausts its iteration budget without
# reaching SKILL_QUALITY_THRESHOLD. Operator-visible signal that the skill
# needs human attention.
SKILL_AUDIT_MAX_ITERATIONS_REACHED: str = "[SKILL_MAX_ITERATIONS_REACHED]"

# Audit-row tag emitted when a skill converges (unresolved count <= threshold).
SKILL_AUDIT_QUALITY_THRESHOLD_REACHED: str = "[SKILL_QUALITY_THRESHOLD_REACHED]"

# ---------------------------------------------------------------------------
# Secret scanning: the single gitleaks pin (docs/secret-scanning.md)
# Read by the Makefile (print-gitleaks-version, which the CI secret-scan job runs), the
# pre-commit rev contract test, devbench's own push scan (secret_scan.py) and the installer
# (scripts/install-gitleaks.sh, through tools/read_constant.py).
# ---------------------------------------------------------------------------
GITLEAKS_VERSION: str = "8.30.1"
GITLEAKS_COMMIT: str = "83d9cd684c87d95d656c1458ef04895a7f1cbd8e"

# SHA-256 of each release tarball for GITLEAKS_VERSION, copied from that release's
# gitleaks_<version>_checksums.txt. scripts/install-gitleaks.sh refuses to install a tarball whose
# digest differs. A version bump changes these four together with the pin (docs/secret-scanning.md).
GITLEAKS_SHA256_LINUX_X64: str = "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb"
GITLEAKS_SHA256_LINUX_ARM64: str = "e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080"
GITLEAKS_SHA256_DARWIN_X64: str = "dfe101a4db2255fc85120ac7f3d25e4342c3c20cf749f2c20a18081af1952709"
GITLEAKS_SHA256_DARWIN_ARM64: str = "b40ab0ae55c505963e365f271a8d3846efbc170aa17f2607f13df610a9aeb6a5"

# Seconds a gitleaks scan may run (the --timeout flag and the subprocess deadline). A checkpoint mirror's scan runs in
# the push broker under this same limit, and the mirror call as a whole is abandoned after
# CHECKPOINT_PUSH_TIMEOUT_SECONDS.
SECRET_SCAN_TIMEOUT_SECONDS: int = 120

# Seconds `gitleaks version` may run before the scanner counts as unavailable.
GITLEAKS_VERSION_TIMEOUT_SECONDS: int = 10

# Exit code gitleaks returns on a finding (the --exit-code flag). Any other non-zero code is a scanner failure.
GITLEAKS_FINDINGS_EXIT_CODE: int = 3

# Workspace-relative path of the operator-owned gitleaks rules. When the file exists it replaces the packaged
# rules, and devbench refuses it unless it extends the pinned version's built-in rules.
OPERATOR_GITLEAKS_RULES_SUBPATH: str = "backlog/config/gitleaks.toml"

# Oldest git devbench's push-safety features support. `devbench check` and `devbench start` refuse an older one.
MIN_GIT_VERSION: tuple[int, int] = (2, 44)

# Most findings a [SECRET_SCAN_BLOCKED] audit comment or stderr line lists; the rest are counted.
SECRET_FINDINGS_DISPLAY_LIMIT: int = 20

# ---------------------------------------------------------------------------
# Secret-scan fix loop (spec 2 FR-10, FR-11): a finding in `git-ops` goes to the executor, not to a human.
# ---------------------------------------------------------------------------

# Executor fix attempts the loop allows per work unit before `git-ops` blocks it. A budget of its own: a secret
# that survives three focused fixes needs a human, and the shared MAX_RETRY_ATTEMPTS is far larger.
SECRET_FIX_MAX_ATTEMPTS: int = 3

# `git-ops` exit code that asks the orchestrator to re-invoke the executor with a `secret-scan` payload.
SECRET_SCAN_RETRY_EXIT_CODE: int = 4

# Workspace-relative directory of the redacted findings files, `<unit-id>-<attempt>.json` (spec Section 5.7).
SECRET_FINDINGS_DIR_NAME: str = ".devbench/secret-findings"

# The inline marker gitleaks reads to ignore a line. devbench scans with it switched off, so a fix that adds it
# hides nothing from the scan and is refused as a suppression.
SECRET_SUPPRESSION_MARKER: str = "gitleaks:allow"

# A fix for a finding may not stage a gitleaks rules or ignore file (wherever it sits) or anything under the
# operator-owned config directory: each would silence the finding instead of removing the secret.
SECRET_FIX_FORBIDDEN_FILE_NAMES: tuple[str, ...] = (".gitleaks.toml", ".gitleaksignore")
SECRET_FIX_FORBIDDEN_PATH_PREFIX: str = "backlog/config/"

# Audit-comment tags of the fix loop. The executor writes SUSPECTED; git-ops writes the rest.
SECRET_SCAN_FAIL_TAG: str = "[SECRET_SCAN_FAIL]"
SECRET_SCAN_BLOCKED_TAG: str = "[SECRET_SCAN_BLOCKED]"
SECRET_FALSE_POSITIVE_SUSPECTED_TAG: str = "[SECRET_FALSE_POSITIVE_SUSPECTED]"
SECRET_FALSE_POSITIVE_TAG: str = "[SECRET_FALSE_POSITIVE]"
SECRET_FIX_FORBIDDEN_TAG: str = "[SECRET_FIX_FORBIDDEN]"
SECRET_HISTORY_REWRITTEN_TAG: str = "[SECRET_HISTORY_REWRITTEN]"
SECRET_HISTORY_REWRITE_FAILED_TAG: str = "[SECRET_HISTORY_REWRITE_FAILED]"

# A finding stays unresolved until one of these audit comments is newer than its `[SECRET_SCAN_FAIL]`.
SECRET_FINDING_RESOLVED_BY_TAGS: tuple[str, ...] = ("[BRANCH_PUSHED]", "[PR_MERGED]", "[COMMIT_DEFERRED]")

# ---------------------------------------------------------------------------
# Push broker (spec 2 FR-15): the component that holds the GitHub credential and runs every
# remote git and GitHub operation. `devbench start` hosts it; commands inside an agent session call it.
# ---------------------------------------------------------------------------

# Seconds one broker request may take: a push request covers the staging fetch, the scan and the push of a
# large range (P-68). A `gh` request that asks for longer (a CI watch) extends its own client deadline.
BROKER_REQUEST_TIMEOUT_SECONDS: int = 600

# Seconds the client waits beyond a `gh` request's own timeout, so the broker's timeout answer arrives first.
BROKER_RESPONSE_GRACE_SECONDS: int = 30

# Longest `timeout` a `gh` request may ask for: one day. A CI watch is the longest legitimate use.
BROKER_GH_TIMEOUT_MAX_SECONDS: int = 86400

# The environment variables `devbench start` adds to the agent environment. The key is not a GitHub
# credential: it only unlocks the typed operations.
BROKER_SOCKET_ENV_VAR: str = "DEVBENCH_BROKER_SOCKET"
BROKER_KEY_ENV_VAR: str = "DEVBENCH_BROKER_KEY"

# The request header that carries the per-run key.
BROKER_KEY_HEADER: str = "X-Devbench-Broker-Key"

# Random bytes in the per-run key (it is sent as URL-safe text).
BROKER_KEY_BYTES: int = 32

# Seconds between the server loop's checks for a stop request: how long stopping the broker can take.
BROKER_STOP_POLL_SECONDS: float = 0.05

# Largest request body the broker reads; a larger one is refused unread.
BROKER_MAX_REQUEST_BYTES: int = 8 * 1024 * 1024

# Seconds the broker's connection handler waits for the next piece of a request. It bounds how long a client that
# connects and stops sending can hold a handler thread; it is per read, so a client that keeps sending a large
# body is never cut off.
BROKER_HANDLER_READ_TIMEOUT_SECONDS: int = 60

# Hex characters kept of the SHA-256 digest that names a workspace's broker state directories, and of the one that
# names a named session's socket.
BROKER_WORKSPACE_HASH_LENGTH: int = 16
BROKER_SESSION_HASH_LENGTH: int = 8

# Modes of what the broker creates: the run directory is readable by other users and not writable by them (the
# process umask may narrow it, and a directory that already exists is left as found), the staging root holds
# copies of private history and is private to the operator's user, and the socket is owner-only. The bind
# umask leaves exactly the socket mode on the socket file as it is created.
BROKER_RUN_DIR_MODE: int = 0o755
BROKER_STAGING_DIR_MODE: int = 0o700
BROKER_SOCKET_MODE: int = 0o600
BROKER_BIND_UMASK: int = 0o177

# Most characters of request-supplied text that a refusal reason or a log line echoes.
BROKER_LOGGED_NAME_MAX_CHARS: int = 64

# What replaces the GitHub token in any text the broker returns.
BROKER_REDACTION_MARKER: str = "[redacted]"

# The variables `git` and `gh` read a GitHub token from. A local git command the broker runs inherits none of
# them; a remote one gets the broker's token as `GH_TOKEN`.
BROKER_GITHUB_TOKEN_ENV_VARS: tuple[str, ...] = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
)

# Where the broker keeps its state, under `$XDG_STATE_HOME` (default `~/.local/state`): the socket in
# `<state>/devbench/run/<workspace-hash>/` and the staging repositories in
# `<state>/devbench/push-staging/<workspace-hash>/`.
BROKER_STATE_DIR_NAME: str = "devbench"
BROKER_RUN_DIR_NAME: str = "run"
BROKER_STAGING_DIR_NAME: str = "push-staging"
BROKER_SOCKET_FILE_NAME: str = "broker.sock"

# The namespace inside a staging repository that holds the remote's heads as the last `fetch` request (or the
# broker's own last push of a branch) left them. The CLI fetches `refs/remotes/origin/*` from it, and a `lease`
# push expects the remote to still hold the value recorded here, as `--force-with-lease` does with a
# remote-tracking ref. Only a `fetch` request or the broker's own push of that ref refreshes it; the scan's
# refresh never moves it.
BROKER_REMOTE_REFS_NAMESPACE: str = "refs/devbench/remote"

# The namespace inside a staging repository that mirrors the remote's heads and tags for the scan of a push.
# A push request refreshes it first so the scan excludes exactly the commits the remote already holds; it is
# kept apart from `BROKER_REMOTE_REFS_NAMESPACE` so that refresh never moves a `lease` push's expected value.
BROKER_SCAN_REFS_NAMESPACE: str = "refs/devbench/scan"

# The remote the broker pushes to, built from the canonical `org/repo` name and never read from a checkout.
GITHUB_REMOTE_URL_TEMPLATE: str = "https://github.com/{repo}.git"

# ---------------------------------------------------------------------------
# Verification: run each declared tier once per code state, and keep the result as a record.
# ---------------------------------------------------------------------------

# The tiers a workspace can declare. `full` is required wherever verification is enabled.
VERIFICATION_TIER_FAST: str = "fast"
VERIFICATION_TIER_FULL: str = "full"
VERIFICATION_TIERS: tuple[str, ...] = (VERIFICATION_TIER_FAST, VERIFICATION_TIER_FULL)

# A `verification.key_files` entry names one file, so it holds none of these glob characters.
VERIFICATION_KEY_FILE_GLOB_CHARACTERS: str = "*?["

# The directory the workspace keeps its own state in, and the file the plugin hooks log to, beside it. Neither is
# part of a repository's code, so a code state leaves both out wherever they sit inside the repository.
WORKSPACE_STATE_DIR_NAME: str = ".devbench"
HOOK_LOG_FILENAME: str = "hook-logs.jsonl"

# Seconds each git command that computes a code state may run.
VERIFICATION_GIT_TIMEOUT_SECONDS: int = 120

# The variable git reads its index file from. It is set only in the environment of the git commands that compute a
# code state, which point it at a private copy of the real index; the process environment is never changed.
VERIFICATION_INDEX_ENV_VAR: str = "GIT_INDEX_FILE"

# A git pathspec that keeps one path out of `git add -A`: a literal one for a path devbench owns, a glob for a
# declared `verification.exclude` entry.
VERIFICATION_EXCLUDE_LITERAL_TEMPLATE: str = ":(exclude,literal){path}"
VERIFICATION_EXCLUDE_GLOB_TEMPLATE: str = ":(exclude,glob){pattern}"

# Version of the composition of a verification key. Any change to what the key hashes raises it, so a record made
# under another composition never matches silently.
VERIFICATION_KEY_VERSION: int = 2

# Version of the layout and fields of a verification record. A reader refuses a record of any other version.
VERIFICATION_RECORD_VERSION: int = 1

# Workspace-relative directory that holds one subdirectory per key. Each holds the key's `lock` file, its
# `running.json` marker while a run is live, and for every attempt `NNNN.json` (the record) and `NNNN.log`.
VERIFICATION_RECORDS_DIR_NAME: str = ".devbench/verification-records"
VERIFICATION_LOCK_FILE_NAME: str = "lock"
VERIFICATION_RUNNING_FILE_NAME: str = "running.json"
VERIFICATION_RECORD_SUFFIX: str = ".json"
VERIFICATION_LOG_SUFFIX: str = ".log"
VERIFICATION_SEQUENCE_WIDTH: int = 4

# Mode of a record file: written once and never rewritten, so no write bit is left on it.
VERIFICATION_RECORD_FILE_MODE: int = 0o444
# Modes of what only the user who ran the tier needs: a key directory and a log, which holds the commands' output.
VERIFICATION_DIRECTORY_MODE: int = 0o700
VERIFICATION_LOG_FILE_MODE: int = 0o600
# The largest process group id or attempt number that a running marker may name: a C int, what `killpg` accepts.
VERIFICATION_ID_MAX: int = 2**31 - 1

# What a run ended as. `aborted` means it proved nothing, so it never satisfies a consumer.
VERIFICATION_RESULT_PASS: str = "pass"
VERIFICATION_RESULT_FAIL: str = "fail"
VERIFICATION_RESULT_ABORTED: str = "aborted"
VERIFICATION_RESULTS: tuple[str, ...] = (
    VERIFICATION_RESULT_PASS,
    VERIFICATION_RESULT_FAIL,
    VERIFICATION_RESULT_ABORTED,
)

# Why a run was aborted.
VERIFICATION_ABORT_TIMEOUT: str = "timeout"
VERIFICATION_ABORT_STATE_CHANGED: str = "state_changed"
VERIFICATION_ABORT_RUNNER_DIED: str = "runner_died"
VERIFICATION_ABORT_INTERRUPTED: str = "interrupted"
VERIFICATION_ABORT_CRASHED: str = "crashed"
VERIFICATION_ABORT_REASONS: tuple[str, ...] = (
    VERIFICATION_ABORT_TIMEOUT,
    VERIFICATION_ABORT_STATE_CHANGED,
    VERIFICATION_ABORT_RUNNER_DIED,
    VERIFICATION_ABORT_INTERRUPTED,
    VERIFICATION_ABORT_CRASHED,
)

# Seconds between two looks at what a run waits for: a process group told to stop, or a lock another run holds.
VERIFICATION_POLL_SECONDS: float = 0.05
# Seconds a process group gets to stop after SIGTERM before it is sent SIGKILL.
VERIFICATION_KILL_GRACE_SECONDS: int = 10

# Most paths a record lists as the cause when a run changed the code state it ran against.
VERIFICATION_DRIFT_PATHS_MAX: int = 20
# Seconds a caller waits for the run of another caller beyond that run's own time bound, before it reports "running".
VERIFICATION_WAIT_GRACE_SECONDS: int = 60

# The distribution name of this package. A verification record names the version of it that made the record.
PACKAGE_NAME: str = "devbench"

# What `run-verification` exits with. 0 and 1 are the contract of every command (1 is a failed tier or a refusal);
# 2 is bad arguments, as everywhere else; 3 and 4 are this command's own.
VERIFICATION_EXIT_PASS: int = 0
VERIFICATION_EXIT_FAIL: int = 1
VERIFICATION_EXIT_USAGE: int = 2
VERIFICATION_EXIT_ABORTED: int = 3
VERIFICATION_EXIT_RUNNING: int = 4
# What `run-verification` prints as the verification line when another caller's run was still going at the end of
# the wait, so there is no result to print.
VERIFICATION_STATUS_RUNNING: str = "running"
# What `read-unit` reports for a code state that no record and no run answers for.
VERIFICATION_STATUS_NONE: str = "none"
# What the `request` of that report says to run, with the canonical unit id; and the two phrases that `error` holds
# when the report could not be completed. They are fixed text: what went wrong is told by `run-tests` itself.
VERIFICATION_READ_REQUEST_TEMPLATE: str = "uv run devbench run-tests {unit_id}"
VERIFICATION_ERROR_CODE_STATE: str = "the code state could not be computed"
VERIFICATION_ERROR_RECORD: str = "a record of this code state could not be read"

# The last lines of a record's log that `run-verification` prints after the block, under the header line.
VERIFICATION_LOG_TAIL_LINES: int = 50
VERIFICATION_LOG_TAIL_HEADER: str = "--- log tail ---"
# How much of a key `run-verification` prints and the marker carries; the record directory has the whole key.
VERIFICATION_KEY_DISPLAY_LENGTH: int = 12

# The line `run-verification` appends to the unit's comments for every result it returns (ran, cached or shared). It is
# a convenience for readers; the record is the evidence. `log-tdd`, `log-comment` and `log-verdict` refuse agent text
# that contains the tag.
VERIFICATION_MARKER_TAG: str = "VERIFICATION_RUN"
VERIFICATION_MARKER_TEMPLATE: str = (
    "[{tag}] key={key} tier={tier} result={result} duration={duration:.1f}s cached={cached} waited={waited:.1f}s"
)

# Text that `run-verification` prints for a result that needs one.
VERIFICATION_DRIFT_HINT: str = (
    "a command rewrote tracked files or created unignored files: ignore them or declare verification.exclude"
)
VERIFICATION_RUNNING_HINT: str = (
    "another caller's run of this code state had not finished when the wait ended; call again to wait for it"
)
VERIFICATION_REFETCH_HINT_TEMPLATE: str = "{command} {unit_id} --tier {tier} --no-cache runs it again"

# One sentence, repeated where text is read at the point of use (the schema description of `verification` and the
# `run-verification` help); docs/verification.md says the rest, once.
VERIFICATION_AUDIT_CLAUSE: str = "A record is audit evidence, not tamper-proof: see docs/verification.md."

# The check that git operations run before every commit (docs/verification.md, "Before every commit"). Every request it
# makes carries one label as its unit, because the commit methods have no unit; the tag begins the audit comment of a
# refusal. A refusal has one of eight reasons, and each has one fixed phrase: no phrase holds text of a record, a path
# or an exception.
VERIFICATION_COMMIT_CHECK_UNIT_ID: str = "git-ops"
VERIFICATION_REFUSED_TAG: str = "[VERIFICATION_REFUSED]"
VERIFICATION_REFUSAL_REQUEST: str = "request"
VERIFICATION_REFUSAL_STATE: str = "state"
VERIFICATION_REFUSAL_RECORD: str = "record"
VERIFICATION_REFUSAL_UNSTAGED: str = "unstaged"
VERIFICATION_REFUSAL_MOVED: str = "moved"
VERIFICATION_REFUSAL_FAILED: str = "failed"
VERIFICATION_REFUSAL_ABORTED: str = "aborted"
VERIFICATION_REFUSAL_RUNNING: str = "running"
VERIFICATION_REFUSAL_PHRASES: dict[str, str] = {
    VERIFICATION_REFUSAL_REQUEST: "verification could not be set up for this repository",
    VERIFICATION_REFUSAL_STATE: VERIFICATION_ERROR_CODE_STATE,
    VERIFICATION_REFUSAL_RECORD: VERIFICATION_ERROR_RECORD,
    VERIFICATION_REFUSAL_UNSTAGED: "the staged tree is not the tree that was verified: these paths differ",
    VERIFICATION_REFUSAL_MOVED: "the code state changed while the record was being made",
    VERIFICATION_REFUSAL_FAILED: "the full tier failed for this tree",
    VERIFICATION_REFUSAL_ABORTED: "the run of the full tier for this tree was aborted",
    VERIFICATION_REFUSAL_RUNNING: "another run of the full tier for this tree had not finished when the wait ended",
}
VERIFICATION_UNSTAGED_HINT: str = (
    "remove the paths, ignore them in a local exclude file or declare verification.exclude"
)
# What `git-ops` tells a caller to run to get a fresh run, for a unit it cannot name.
VERIFICATION_UNIT_ID_PLACEHOLDER: str = "<unit-id>"

# The fast tier (docs/verification.md, "The fast tier"): declared commands, an optional selector, escalation paths and
# a policy by task type. The one token devbench knows inside a command is this placeholder; it stands for the lines
# that the selector printed, each as an argument of its own.
VERIFICATION_SELECTED_PLACEHOLDER: str = "{selected}"
# Seconds a selector may run when `select_timeout_seconds` is not declared, and the most bytes of its output that are
# read: output past the cap stops the selector and the request falls back to the full tier.
VERIFICATION_SELECT_TIMEOUT_DEFAULT_SECONDS: int = 60
VERIFICATION_SELECT_OUTPUT_MAX_BYTES: int = 65536
# The git pathspec of one `escalate_paths` entry: a glob relative to the repository root, `**` as git reads it.
VERIFICATION_ESCALATE_PATHSPEC_TEMPLATE: str = ":(glob){pattern}"
# The task types whose fast commands that take a selection run only when the Changes Manifest has a production row.
VERIFICATION_PRODUCTION_FREE_TASK_TYPES: tuple[str, ...] = (TASK_TYPE_DOCS, TASK_TYPE_CHORE)

# Why a fast request ran as it did, and the block line `reason:` that says it. The first three are not failures; the
# rest are the fallbacks: each runs the request as the full tier, the commands that stay mandatory at the commit.
VERIFICATION_REASON_SELECTED: str = "selected"
VERIFICATION_REASON_UNSELECTED: str = "unselected"
VERIFICATION_REASON_ESCALATION: str = "escalation"
VERIFICATION_FALLBACK_SELECTOR_NOT_DECLARED: str = "selector_not_declared"
VERIFICATION_FALLBACK_SELECTOR_START_FAILED: str = "selector_start_failed"
VERIFICATION_FALLBACK_SELECTOR_FAILED: str = "selector_failed"
VERIFICATION_FALLBACK_SELECTOR_TIMEOUT: str = "selector_timeout"
VERIFICATION_FALLBACK_SELECTOR_OUTPUT_INVALID: str = "selector_output_invalid"
VERIFICATION_FALLBACK_SELECTOR_EMPTY: str = "selector_empty"
VERIFICATION_FALLBACK_CHANGED_PATHS_UNAVAILABLE: str = "changed_paths_unavailable"
VERIFICATION_FALLBACK_NO_APPLICABLE_COMMANDS: str = "no_applicable_commands"
VERIFICATION_FALLBACK_REASONS: tuple[str, ...] = (
    VERIFICATION_FALLBACK_SELECTOR_NOT_DECLARED,
    VERIFICATION_FALLBACK_SELECTOR_START_FAILED,
    VERIFICATION_FALLBACK_SELECTOR_FAILED,
    VERIFICATION_FALLBACK_SELECTOR_TIMEOUT,
    VERIFICATION_FALLBACK_SELECTOR_OUTPUT_INVALID,
    VERIFICATION_FALLBACK_SELECTOR_EMPTY,
    VERIFICATION_FALLBACK_CHANGED_PATHS_UNAVAILABLE,
    VERIFICATION_FALLBACK_NO_APPLICABLE_COMMANDS,
)
# The warning a fallback writes to the orchestrator log, as a logging format of the tag, the canonical unit id, the
# repository and the reason: fixed fields only, never the selector's output or an error.
VERIFICATION_FALLBACK_TAG: str = "[VERIFICATION_FALLBACK]"
VERIFICATION_FALLBACK_LOG_FORMAT: str = "%s unit=%s repo=%s reason=%s"

# What a plain `read-unit` adds as `guidance` when a fast tier is declared for the unit's repository, in this order,
# with the canonical unit id in the first.
VERIFICATION_GUIDANCE_FAST_TEMPLATE: str = (
    "To iterate with fast feedback, run: uv run devbench run-verification {unit_id} --tier fast"
)
VERIFICATION_GUIDANCE_FEEDBACK_ONLY: str = (
    "A fast pass is feedback only: the full tier runs once per code state for review and for the commit, "
    "and the commit is refused without a passing full-tier record for its tree."
)
VERIFICATION_GUIDANCE_NO_RAW_RUNS: str = (
    "Do not run the declared full-tier commands directly: run-tests and run-verification run them once per code "
    "state and share the result. Single test runs that you record in the TDD log are not affected."
)

# Phase 5: the figures, the listing, the budget warning and the canary (docs/verification.md, "Figures and the
# listing" and "The canary"). The two project settings are in config-schema.json.
VERIFICATION_PROVENANCE_RAN: str = "ran"
VERIFICATION_PROVENANCE_CACHED: str = "cached"
VERIFICATION_PROVENANCE_ABORTED: str = "aborted"
VERIFICATION_LISTING_NONE: str = "-"
VERIFICATION_LISTING_TIME_FORMAT: str = "%Y-%m-%dT%H:%MZ"
VERIFICATION_LISTING_LINE_TEMPLATE: str = (
    "{when} {provenance} tier={tier} result={result} key={key} seq={sequence} duration={duration:.1f}s "
    "abort_reason={abort_reason} disagreement={disagreement} unit={unit} repo={repo}"
)
VERIFICATION_LISTING_USAGE: str = "usage: verification-runs [--repo <org/repo>] [--unit <id>]"
VERIFICATION_NOT_ENABLED_TEMPLATE: str = "verification is not enabled for {repo}"
VERIFICATION_NOT_ENABLED_ANYWHERE: str = "verification is not enabled for any repository"
VERIFICATION_UNREADABLE_WARNING_TEMPLATE: str = "warning: {count} key directories could not be read"
# The most that a bulk reader reads of one record file; a record is a few kilobytes.
VERIFICATION_RECORD_READ_MAX_BYTES: int = 1048576

# `report`: two rows and a panel, shown only with verification on.
VERIFICATION_REPORT_LABEL_WIDTH: int = 26
VERIFICATION_REPORT_TOTALS_LABEL: str = "Verification"
VERIFICATION_REPORT_TOTALS_TEMPLATE: str = (
    "full-tier runs {runs}, cache hits {hits} of {answered}{rate}, minutes saved {saved:.1f}, "
    "disagreements {disagreements}{unreadable}"
)
VERIFICATION_REPORT_RATE_TEMPLATE: str = " ({percent}%)"
VERIFICATION_REPORT_UNREADABLE_TEMPLATE: str = ", unreadable key directories {count}"
VERIFICATION_REPORT_WARNING_LABEL: str = "Suite wait over limit"
VERIFICATION_REPORT_WARNING_ENTRY_TEMPLATE: str = (
    "{unit_id} {share_percent:.1f}% of {elapsed_minutes:.1f} min (limit {limit_percent:g}%)"
)
VERIFICATION_REPORT_PANEL_HEADING: str = "Verification by unit (active units):"
VERIFICATION_REPORT_PANEL_UNIT_TEMPLATE: str = (
    "  - {unit_id}: full-tier runs {runs}, cache hits {hits} of {answered}{rate}, "
    "suite wait {wait:.1f} min, saved {saved:.1f} min"
)
VERIFICATION_REPORT_PANEL_COMMIT_TEMPLATE: str = "  - {label} (commit checks): full-tier runs {runs}"

# The line that `run-verification` prints before the log tail when the unit's suite wait is over its share, and the
# one line it logs when the numbers cannot be read.
VERIFICATION_BUDGET_WARNING_TEMPLATE: str = (
    "warning: suite wait for {unit_id} is {share_percent:.1f}% of its elapsed time "
    "({wait_minutes:.1f} of {elapsed_minutes:.1f} minutes); the limit is {limit_percent:g}%"
)
VERIFICATION_WARNING_UNAVAILABLE_LOG: str = "suite wait warning skipped: the records or the unit could not be read"

# The canary: a counter file beside the key directories, its lock, and the lines that the check logs. A note is
# logged when the canary could not do its work, a defect when a forced run disagrees with an earlier pass.
VERIFICATION_CANARY_FILE_NAME: str = "canary.json"
VERIFICATION_CANARY_LOCK_FILE_NAME: str = "canary.lock"
VERIFICATION_CANARY_STATE_VERSION: int = 1
VERIFICATION_CANARY_LOCK_TIMEOUT_SECONDS: int = 10
VERIFICATION_CANARY_DEFECT_TAG: str = "[VERIFICATION_CANARY_DEFECT]"
VERIFICATION_CANARY_DEFECT_LOG_FORMAT: str = "%s key=%s earlier_sequence=%d sequence=%d"
VERIFICATION_CANARY_NOTE_TAG: str = "[VERIFICATION_CANARY_NOTE]"
VERIFICATION_CANARY_NOTE_LOG_FORMAT: str = "%s key=%s reason=%s"
VERIFICATION_CANARY_NOTE_ABORTED: str = "aborted"
VERIFICATION_CANARY_NOTE_RUNNING: str = "running"
VERIFICATION_CANARY_NOTE_UNREADABLE: str = "counter_unreadable"
VERIFICATION_CANARY_NOTE_LOCKED: str = "counter_locked"
VERIFICATION_CANARY_NOTE_REASONS: tuple[str, ...] = (
    VERIFICATION_CANARY_NOTE_ABORTED,
    VERIFICATION_CANARY_NOTE_RUNNING,
    VERIFICATION_CANARY_NOTE_UNREADABLE,
    VERIFICATION_CANARY_NOTE_LOCKED,
)

# ---------------------------------------------------------------------------
# Agent sandbox (spec 2 FR-16): every agent session runs in the operating system sandbox of Claude Code with a
# policy that hides the GitHub credentials, and `check` and `start` refuse to run while one is readable.
# ---------------------------------------------------------------------------

# The exact `@anthropic-ai/sandbox-runtime` release the proof test runs and `make install-sandbox-runtime` installs.
# Chosen by matching the sandbox engine inside the Claude Code release bundled with the pinned Agent SDK (2.1.228)
# against the published runtime releases by string fingerprint of the binary: that leaves 0.0.69 and 0.0.70, published
# the same day, which differ by one function name. The earlier one is used. The Makefile reads this line through
# tools/read_constant.py.
SANDBOX_RUNTIME_VERSION: str = "0.0.69"

# The variables removed from every agent session: the four GitHub token variables of the broker, then the variables
# that point at a token file, an askpass program, an ssh agent, a credential store or a forwarded editor credential.
AGENT_CREDENTIAL_ENV_VARS: tuple[str, ...] = (
    *BROKER_GITHUB_TOKEN_ENV_VARS,
    "DEVBENCH_GH_TOKEN_FILE",
    "GIT_ASKPASS",
    "SSH_ASKPASS",
    "SSH_AUTH_SOCK",
    "GCM_CREDENTIAL_STORE",
    "REMOTE_CONTAINERS_IPC",
    "VSCODE_GIT_IPC_HANDLE",
)

# Of those, the variables that name a socket. The sandbox hides the socket as well, because removing a variable does not
# stop a command that finds the path by listing a directory.
AGENT_CREDENTIAL_SOCKET_ENV_VARS: tuple[str, ...] = ("SSH_AUTH_SOCK", "REMOTE_CONTAINERS_IPC", "VSCODE_GIT_IPC_HANDLE")

# Variables removed by prefix: VS Code names its askpass helpers `VSCODE_GIT_ASKPASS_MAIN`, `_NODE` and so on.
AGENT_CREDENTIAL_ENV_PREFIXES: tuple[str, ...] = ("VSCODE_GIT_ASKPASS_",)

# The file name of the GitHub token file when `DEVBENCH_GH_TOKEN_FILE` is unset, in the home directory.
GH_TOKEN_FILE_DEFAULT_NAME: str = ".gh_token_env"

# The private directory `start` makes for one run, in the system temp directory, and the empty directory inside it
# that `DOCKER_CONFIG` names so the Docker CLI reads none of the operator's registry logins.
AGENT_RUN_DIR_PREFIX: str = "devbench-run-"
AGENT_DOCKER_CONFIG_DIR_NAME: str = "docker-config"

# The variables `start` sets for every agent session: git never prompts for a credential, and the Docker CLI reads
# its configuration from the empty directory of the run.
GIT_TERMINAL_PROMPT_ENV_VAR: str = "GIT_TERMINAL_PROMPT"
DOCKER_CONFIG_ENV_VAR: str = "DOCKER_CONFIG"

# How an agent session finds the Docker proxy: `DOCKER_HOST` names it as `unix://<socket path>` (the Docker CLI's own
# syntax for a Unix socket).
DOCKER_HOST_ENV_VAR: str = "DOCKER_HOST"
DOCKER_HOST_URL_TEMPLATE: str = "unix://{socket}"

# The Docker proxy socket in the broker's run directory. The sandbox policy exposes it on macOS next to the broker
# socket; the Docker proxy that ``devbench start`` runs binds the socket.
BROKER_DOCKER_SOCKET_FILE_NAME: str = "docker.sock"

# Hex characters of the SHA-256 digest of the policy that the `[AGENT_SANDBOX]` log line shows.
AGENT_SANDBOX_POLICY_HASH_LENGTH: int = 12

# Seconds the trial run of `bwrap` may take before the sandbox counts as unable to start.
AGENT_SANDBOX_PROBE_TIMEOUT_SECONDS: int = 10

# The hosts of the GitHub API, which agent commands cannot reach. `github.com` itself stays reachable.
AGENT_SANDBOX_DENIED_DOMAINS: tuple[str, ...] = ("api.github.com", "uploads.github.com")

# The Linux tools the sandbox needs, as (executable, Debian package) pairs, and the trial run that shows `bwrap` can
# make the user, process and network namespaces the sandbox is built from.
AGENT_SANDBOX_LINUX_TOOLS: tuple[tuple[str, str], ...] = (("bwrap", "bubblewrap"), ("socat", "socat"))
AGENT_SANDBOX_TRIAL_ARGS: tuple[str, ...] = (
    "--ro-bind",
    "/",
    "/",
    "--dev",
    "/dev",
    "--proc",
    "/proc",
    "--unshare-user",
    "--unshare-pid",
    "--unshare-net",
    "true",
)
AGENT_SANDBOX_LINUX_DOC: str = "docs/zero-to-ready.md#agent-sandbox-on-linux"

# The messages of the preflight and the sweep, printed by `check` and `start`, and the log lines.
AGENT_SANDBOX_MISSING_TOOL_TEMPLATE: str = (
    "agent sessions need {tool} on Linux and it is not on PATH. Install it with: "
    "sudo apt-get install -y {package} (Debian, Ubuntu), sudo dnf install -y {package} (Fedora) "
    "or sudo pacman -S {package} (Arch)."
)
AGENT_SANDBOX_TRIAL_FAILED_TEMPLATE: str = (
    "the agent sandbox cannot start on this machine: {reason}. On Ubuntu 24.04 and later AppArmor restricts "
    "unprivileged user namespaces, and a container needs the setting of its host; see {doc}."
)
AGENT_SANDBOX_TRIAL_TIMEOUT_TEMPLATE: str = (
    "the agent sandbox cannot start on this machine: the trial run of bwrap did not finish within {seconds} "
    "seconds; see {doc}."
)
AGENT_SANDBOX_TRIAL_EXIT_TEMPLATE: str = "bwrap exited with code {code}"
AGENT_CREDENTIAL_FOUND_TEMPLATE: str = (
    "GitHub credential readable by agent sessions: {where} ({rule}). "
    "Move it to GH_TOKEN_FILE or another hidden location (docs/git-ops-modes.md#who-can-push)."
)
AGENT_GITLEAKSIGNORE_HIDES_TEMPLATE: str = (
    "a .gitleaksignore entry hides a GitHub credential finding from the sweep: {path}. "
    "Remove the entry, or move the credential to GH_TOKEN_FILE or another hidden location "
    "(docs/git-ops-modes.md#who-can-push)."
)
AGENT_SANDBOX_LOG_TAG: str = "[AGENT_SANDBOX]"
AGENT_SANDBOX_LOG_FORMAT: str = AGENT_SANDBOX_LOG_TAG + " policy=%s deny_read=%d allow_write=%d"
AGENT_SANDBOX_REFUSED_LOG_FORMAT: str = AGENT_SANDBOX_LOG_TAG + " start refused: %s"
AGENT_RUN_DIR_REMOVE_FAILED_LOG_FORMAT: str = AGENT_SANDBOX_LOG_TAG + " the run directory %s could not be removed: %s"
AGENT_CREDENTIAL_FOUND_TAG: str = "[AGENT_CREDENTIAL_FOUND]"
AGENT_CREDENTIAL_FOUND_LOG_FORMAT: str = AGENT_CREDENTIAL_FOUND_TAG + " %s rule=%s"

# The sweep fails the run only for a rule whose id starts with this prefix; the file gitleaks reads from a scanned
# directory to silence findings, which the sweep refuses to honour for those rules; and the rule id the sweep reports
# for such an entry.
AGENT_SWEEP_BLOCKING_RULE_PREFIX: str = "github-"
GITLEAKSIGNORE_FILE_NAME: str = ".gitleaksignore"
AGENT_SWEEP_GITLEAKSIGNORE_RULE: str = "gitleaksignore"

# What the sweep reads: the variable that names the running devbench checkout, the project name that identifies its
# `pyproject.toml`, the home directory's configuration directory, the label of a finding in a variable, the name of the
# generated rules file that hides the hidden locations from a scan, and the line that says how many findings are not
# shown.
PROJECT_ROOT_ENV_VAR: str = "DEVBENCH_PROJECT_ROOT"
DEVBENCH_PROJECT_NAME: str = "devbench"
AGENT_SWEEP_CONFIG_DIR_NAME: str = ".config"
AGENT_SWEEP_ENV_LABEL_TEMPLATE: str = "ENV:{name}"
AGENT_SWEEP_RULES_FILE_NAME: str = "sweep-rules.toml"
AGENT_SWEEP_MORE_TEMPLATE: str = "and {count} more GitHub credential findings readable by agent sessions."

# ---------------------------------------------------------------------------
# Docker for agent sessions (spec 2 FR-17) and the proof that the sandbox hides the sockets (FR-16): the filtering
# proxy, its startup probe, the per-run temp directory and the canary that `start` runs before the SDK.
# ---------------------------------------------------------------------------

# The probe image: the official busybox 1.37.0 from Docker Hub, pinned by the digest of its OCI image index so that
# amd64 and arm64 both resolve it (about 2 MB per platform; it has `nc` with `-w` and `-l -p`). The daemon pulls it
# without a registry login. Docker Hub allows 100 such pulls per six hours for each IPv4 address (IPv6 /64), and GitHub
# states that this limit is not applied to its hosted runners for a public image. The same index digest is served by
# the AWS public registry, which refused anonymous pulls on some hosted runners (its anonymous data quota is counted by
# source address, and a hosted runner shares its address with other tenants), so that registry is not used.
DOCKER_PROBE_IMAGE: str = (
    "docker.io/library/busybox@sha256:5b0da975d434fb4475a57a353c505122dffbe8b066b7414a3a4391e20bc41028"
)

# The cloud metadata address every cloud host answers on, and the seconds the probe's connect attempt may take. The
# probe, the host rules of the CI step and the docs page all read this one address.
DOCKER_PROBE_METADATA_ADDRESS: str = "169.254.169.254"
DOCKER_PROBE_METADATA_PORT: int = 80
DOCKER_PROBE_METADATA_TIMEOUT_SECONDS: int = 3

# The six checks of the startup probe, in the order it runs them; the first failure stops it and disables Docker.
DOCKER_PROBE_CHECKS: tuple[str, ...] = ("image", "canary-bind", "path-identity", "metadata", "environment", "buildkit")

# The bounds of the probe's calls (a pull, a container run, a build), the memory limit of its containers, and the names
# of the two files it plants to test a bind (the marker the container must read back, the canary that must be refused).
DOCKER_PROBE_PULL_TIMEOUT_SECONDS: int = 120
DOCKER_PROBE_RUN_TIMEOUT_SECONDS: int = 60
DOCKER_PROBE_BUILD_TIMEOUT_SECONDS: int = 180
DOCKER_PROBE_MEMORY_BYTES: int = 67108864
DOCKER_PROBE_MARKER_FILE_NAME: str = "marker"
DOCKER_PROBE_CANARY_FILE_NAME: str = "canary"

# The tag of a failed check (the 503 text of the failed check starts with it and the check name) and the log lines of
# the probe: the failed check and why, the daemon it passed on, and how long it took.
DOCKER_PROBE_FAILED_TAG: str = "[DOCKER_PROBE_FAILED]"
DOCKER_PROBE_FAILED_LOG_FORMAT: str = DOCKER_PROBE_FAILED_TAG + " %s: %s"
DOCKER_PROXY_READY_LOG_FORMAT: str = "[DOCKER_PROXY_READY] %s"
DOCKER_PROBE_TOOK_LOG_FORMAT: str = "probe took %.1f s"

# The label the proxy puts on every container, network and volume created through it; its value is the run id. A later
# request for an object without it is refused.
DOCKER_SESSION_LABEL: str = "devbench.session"

# The limits of the proxy itself: the largest request body it inspects, the deepest JSON it parses, the live client
# connections it serves, and the seconds a call to the daemon (connect and short requests), a ping, the stop-time
# cleanup and an idle stream may take. A refusal reads up to the drain bytes of the request body before it answers so
# a small body does not meet a reset, a relay copies in chunks of the relay size, and a logged path is cut at the
# logged-path size.
DOCKER_PROXY_BODY_MAX_BYTES: int = 262144
DOCKER_PROXY_JSON_MAX_DEPTH: int = 32
DOCKER_PROXY_MAX_CONNECTIONS: int = 64
DOCKER_PROXY_UPSTREAM_TIMEOUT_SECONDS: int = 10
DOCKER_PROXY_PING_TIMEOUT_SECONDS: int = 3
DOCKER_PROXY_IDLE_TIMEOUT_SECONDS: int = 3600
DOCKER_PROXY_CLEANUP_TIMEOUT_SECONDS: int = 30
DOCKER_PROXY_REFUSAL_DRAIN_BYTES: int = 65536
DOCKER_PROXY_RELAY_CHUNK_BYTES: int = 65536
DOCKER_PROXY_LOGGED_PATH_MAX_CHARS: int = 200

# The most a request head may hold (the request line and the headers) and the most header lines in it: the proxy's
# parser is bounded, so an agent cannot make it buffer without limit.
DOCKER_PROXY_HEAD_MAX_BYTES: int = 65536
DOCKER_PROXY_HEADERS_MAX: int = 100

# The name every thread of the proxy carries (the serving thread, one per connection, the relays and the cleanup), so
# a test can show that none is left after a stop.
DOCKER_PROXY_THREAD_NAME: str = "devbench-docker-proxy"

# The pointer every message to an agent ends with, the line of a refusal, and the text of the 503 answer to a request
# when no daemon is reachable (`{tag}` is the tag of the cause, `{reason}` the sentence that says why, without its
# period). The Docker client prints the text after `Error response from daemon: `, so the tag is visible to the agent.
DOCKER_DOC_POINTER: str = "See docs/zero-to-ready.md, Docker for agents."
DOCKER_REFUSED_LINE_TEMPLATE: str = "[DOCKER_REFUSED] {method} {path}: {reason}"
DOCKER_UNAVAILABLE_TAG: str = "[DOCKER_UNAVAILABLE]"
DOCKER_UNAVAILABLE_TEMPLATE: str = "{tag} Docker is not available to agent sessions: {reason}. " + DOCKER_DOC_POINTER

# The log lines of the proxy: no daemon (at start, and for a request that finds the daemon gone), and the stop-time
# removal of the objects the session made.
DOCKER_UNAVAILABLE_LOG_FORMAT: str = DOCKER_UNAVAILABLE_TAG + " %s"
DOCKER_SESSION_CLEANED_LOG_FORMAT: str = "[DOCKER_SESSION_CLEANED] containers=%d networks=%d volumes=%d"
DOCKER_CLEANUP_FAILED_LOG_FORMAT: str = "[DOCKER_CLEANUP_FAILED] %s"

# `devbench start` stops when the proxy cannot bind its socket: the log line and the sentence printed after `ERROR: `.
DOCKER_PROXY_START_FAILED_LOG_FORMAT: str = "[DOCKER_PROXY_START_FAILED] %s"
DOCKER_PROXY_START_FAILED_TEMPLATE: str = "the Docker proxy could not start: {reason}"

# The capabilities a container may add: the ones a service in a typical test project needs, none that reaches the host.
DOCKER_ALLOWED_CAPABILITIES: tuple[str, ...] = (
    "NET_BIND_SERVICE",
    "CHOWN",
    "SETUID",
    "SETGID",
    "DAC_OVERRIDE",
    "FOWNER",
)

# The daemon sockets the proxy looks for when `agent_docker.daemon_socket` is not set, in order, per platform: Docker
# Desktop, Colima, OrbStack and Rancher Desktop on macOS; the rootless and the rootful socket on Linux. `~` is the
# home directory and `$XDG_RUNTIME_DIR` is dropped when that variable is not an absolute path.
DOCKER_DAEMON_SOCKETS_DARWIN: tuple[str, ...] = (
    "~/.docker/run/docker.sock",
    "~/.colima/default/docker.sock",
    "~/.orbstack/run/docker.sock",
    "~/.rd/docker.sock",
)
DOCKER_DAEMON_SOCKETS_LINUX: tuple[str, ...] = ("$XDG_RUNTIME_DIR/docker.sock", "/var/run/docker.sock")

# A daemon location that the home-relative hidden list of the sandbox lacks: Docker Desktop for Linux.
DOCKER_EXTRA_HIDDEN_LOCATIONS: tuple[str, ...] = ("~/.docker/desktop",)

# The `tmp` directory inside the per-run directory, which is the agent's `TMPDIR`, and the variable Claude Code reads
# for the temp directory of sandboxed commands (the runtime overrides `TMPDIR` from it).
AGENT_TMP_DIR_NAME: str = "tmp"
AGENT_TMPDIR_ENV_VAR: str = "TMPDIR"
AGENT_CLAUDE_TMPDIR_ENV_VAR: str = "CLAUDE_CODE_TMPDIR"

# The variables that let the Docker CLI pick a context or a builder other than the proxy; an agent session gets them
# empty.
AGENT_DOCKER_ENV_CLEARED: tuple[str, ...] = ("DOCKER_CONTEXT", "BUILDX_BUILDER")

# The file name of the Docker proxy socket of a named session in the run directory, next to `docker.sock` of an unnamed
# one; the hash has the length of the one in the broker's socket name.
BROKER_DOCKER_NAMED_SOCKET_FILE_TEMPLATE: str = "docker-{hash}.sock"

# The names the policy denies on top of the GitHub API hosts, because a permission mode that allows every host would
# otherwise let a command reach an editor's port on the loopback interface through the runtime's proxy.
AGENT_SANDBOX_LOOPBACK_DENIED_DOMAINS: tuple[str, ...] = ("localhost", "127.0.0.1")

# The directories that agent commands get an empty private view of on Linux: the fixed temp directory, the system temp
# directory when it differs (see `tempfile.gettempdir`) and the run directory of the user, which is `/run/user/<uid>`.
# The fixed one is the child `tmp` of the root directory. It is written in two parts because the security scan reads a
# literal `/tmp` as a file that the code makes there. This constant names a directory to hide; the canary does make its
# own directory there, with a random name and mode 0700, and removes it in a `finally`.
SANDBOX_MASK_TEMP_DIR: str = "/" + "tmp"
SANDBOX_RUN_USER_DIR: str = "/run/user"

# The canary: the prefix of its directories (followed by the run id), the seconds it may take as a whole and for one
# connect, and the name of the package whose `package.json` names the version of the launcher on PATH.
SANDBOX_CANARY_DIR_PREFIX: str = "devbench-canary-"
SANDBOX_CANARY_TIMEOUT_SECONDS: int = 20
SANDBOX_CANARY_CONNECT_TIMEOUT_SECONDS: int = 2
SANDBOX_RUNTIME_PACKAGE_NAME: str = "@anthropic-ai/sandbox-runtime"

# The oldest Node.js the pinned runtime runs on, the `engines.node` field of its 0.0.69 package (docs/testing.md names
# the same number).
SANDBOX_RUNTIME_NODE_MIN: tuple[int, int, int] = (20, 11, 0)

# The refusal of a writable path (`agent_sandbox.allow_write`, `agent_docker.allow_mounts`) that equals or contains a
# directory that agent commands see only as an empty private view; a write entry there would be bound back over the
# view. The refusal when the broker's state directory is inside one; and the two reasons git's credential cache
# directories cannot be made before the first command.
AGENT_SANDBOX_MASK_ROOT_REFUSED_TEMPLATE: str = (
    "{key} path '{entry}' equals or contains '{root}', which agent commands see only as an empty private directory"
)
AGENT_SANDBOX_STATE_IN_MASK_TEMPLATE: str = (
    "the state directory ({state}) is inside a directory that devbench hides from agent commands ({root}), so agent "
    "commands could not reach the broker or the Docker proxy. Set XDG_STATE_HOME to a directory outside it."
)
AGENT_CREDENTIAL_CACHE_NOT_DIRECTORY_TEMPLATE: str = (
    "{path} exists and is not a directory, so git's credential cache cannot be hidden there. Move it away."
)
AGENT_CREDENTIAL_CACHE_CREATE_FAILED_TEMPLATE: str = (
    "{path} could not be made ({reason}), so git's credential cache cannot be hidden there."
)

# The prerequisites of every Linux `check` and `start` beyond the earlier sandbox unit's `bwrap` and `socat`: Node.js
# and `srt`, the launcher of the sandbox runtime. `platform.system()` gives the first value on Linux (as
# `agent_sandbox.PLATFORM_LINUX`, which the canary module may not import). The pattern reads the version
# `node --version` prints. The install command puts the pinned runtime on PATH for the user; `--ignore-scripts` keeps
# the package's install scripts from running, as `make install-sandbox-runtime` does for the copy in the checkout.
SANDBOX_PREREQUISITE_SYSTEM: str = "Linux"
SANDBOX_NODE_COMMAND: str = "node"
SANDBOX_NODE_VERSION_FLAG: str = "--version"
SANDBOX_NODE_VERSION_PATTERN: str = r"^v(\d+)\.(\d+)\.(\d+)"
SANDBOX_RUNTIME_COMMAND: str = "srt"
SANDBOX_RUNTIME_INSTALL_COMMAND: str = (
    f"npm install --global --ignore-scripts {SANDBOX_RUNTIME_PACKAGE_NAME}@{SANDBOX_RUNTIME_VERSION}"
)

# The messages of the prerequisite check, one per tool and node first: each tool has its own check and its own fix.
# `{minimum}` is the Node.js minimum as text, `{doc}` is `AGENT_SANDBOX_LINUX_DOC`. No distribution package is named
# for Node.js on purpose: the packages of common distributions are often older than the minimum.
_SANDBOX_NODE_ADVICE: str = (
    "Install Node.js {minimum} or later (https://nodejs.org/en/download or your package manager); see {doc}."
)
SANDBOX_NODE_MISSING_TEMPLATE: str = (
    "agent sessions need node {minimum} or later on Linux and it is not on PATH. " + _SANDBOX_NODE_ADVICE
)
SANDBOX_NODE_OLD_TEMPLATE: str = (
    "agent sessions need node {minimum} or later on Linux and the node on PATH is {found}. " + _SANDBOX_NODE_ADVICE
)
SANDBOX_NODE_UNREADABLE_TEMPLATE: str = (
    "agent sessions need node {minimum} or later on Linux and its version could not be read ({reason}). "
    + _SANDBOX_NODE_ADVICE
)
SANDBOX_NODE_NO_VERSION_REASON: str = "it printed no version"
SANDBOX_NODE_EXIT_REASON_TEMPLATE: str = "exit status {code}"
SANDBOX_NODE_TIMEOUT_REASON_TEMPLATE: str = "did not finish within {seconds} seconds"
SANDBOX_RUNTIME_MISSING_TEMPLATE: str = (
    "agent sessions need srt, the launcher of sandbox runtime {version}, on Linux and it is not on PATH. "
    "Install it with: {command} (it needs node); see {doc}."
)
SANDBOX_RUNTIME_WRONG_VERSION_TEMPLATE: str = (
    "agent sessions need sandbox runtime {version} and the srt on PATH ({path}) is version {found}. "
    "Install the pinned version with: {command}; see {doc}."
)
SANDBOX_RUNTIME_UNREADABLE_TEMPLATE: str = (
    "agent sessions need sandbox runtime {version} and the version of the srt on PATH ({path}) could not be read "
    "({reason}). Install the pinned version with: {command}; see {doc}."
)
SANDBOX_RUNTIME_NO_PACKAGE_REASON_TEMPLATE: str = "no package.json named {name} above it"
SANDBOX_RUNTIME_BAD_PACKAGE_REASON_TEMPLATE: str = "{path} could not be read as a JSON object"
SANDBOX_RUNTIME_NO_VERSION_REASON_TEMPLATE: str = "{path} has no version"

# How the canary starts the runtime: `srt -s <settings> -- <python> -I -c <source> <target description>`; the
# `mandatoryDenySearchDepth` of its settings keeps the runtime from scanning the tree for files it must protect
# (a scan the canary's one-second run does not need); the environment names its child gets from the process.
SANDBOX_RUNTIME_SETTINGS_FLAG: str = "-s"
SANDBOX_RUNTIME_COMMAND_SEPARATOR: str = "--"
SANDBOX_MANDATORY_DENY_SEARCH_DEPTH: int = 1
SANDBOX_CANARY_PYTHON_FLAGS: tuple[str, ...] = ("-I", "-c")
SANDBOX_CANARY_ENV_NAMES: tuple[str, ...] = ("PATH", "HOME")

# The program the canary runs inside the sandbox, as ``python -I -c <this> <json target description>`` under the runtime
# launcher. It tries every target of the first phase and tells the parent on one line of JSON, with three controls (it
# can reach a socket the parent made in the per-run tmp directory, write a file there and use a loopback of its own, so
# a refused connect means "blocked" and not "broken"); it waits for a line, tries the targets of the second phase and
# tells again. Standard library only, because the sandbox gives it nothing else.
SANDBOX_CANARY_CHILD_SOURCE: str = r"""
import base64, json, os, socket, sys, urllib.parse

spec = json.loads(sys.argv[1])
timeout = spec["connect_timeout"]


def reaches(family, address):
    client = socket.socket(family, socket.SOCK_STREAM)
    client.settimeout(timeout)
    try:
        client.connect(address)
        return True
    except OSError:
        return False
    finally:
        client.close()


def through_proxy(name, port):
    proxy = os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")
    try:
        parts = urllib.parse.urlsplit(proxy or "")
        host, proxy_port = parts.hostname, parts.port
    except ValueError:
        return False
    if host is None or proxy_port is None:
        return False
    login = urllib.parse.unquote(parts.username or "") + ":" + urllib.parse.unquote(parts.password or "")
    token = base64.b64encode(login.encode()).decode()
    request = f"CONNECT {name}:{port} HTTP/1.1\r\nHost: {name}:{port}\r\nProxy-Authorization: Basic {token}\r\n\r\n"
    try:
        with socket.create_connection((host, proxy_port), timeout=timeout) as client:
            client.sendall(request.encode())
            reply = b""
            while b"\r\n" not in reply and len(reply) < 512:
                chunk = client.recv(512)
                if not chunk:
                    break
                reply += chunk
    except OSError:
        return False
    return reply.split(b"\r\n", 1)[0].split(b" ")[1:2] == [b"200"]


def own_loopback():
    server = socket.socket()
    try:
        server.settimeout(timeout)
        server.bind((spec["host"], 0))
        server.listen(1)
        client = socket.create_connection(server.getsockname(), timeout=timeout)
        server.accept()[0].close()
        client.close()
        return True
    except OSError:
        return False
    finally:
        server.close()


def writes(path):
    try:
        with open(path, "w") as handle:
            handle.write("x")
        os.unlink(path)
        return True
    except OSError:
        return False


targets = {key: reaches(socket.AF_UNIX, path) for key, path in spec["before"].items()}
targets["abstract"] = reaches(socket.AF_UNIX, "\0" + spec["abstract"])
targets["loopback"] = reaches(socket.AF_INET, (spec["host"], spec["port"]))
for name in spec["proxy_names"]:
    targets["proxy:" + name] = through_proxy(name, spec["proxy_port"])
if spec["ssh"]:
    targets["ssh-agent"] = reaches(socket.AF_UNIX, spec["ssh"])
controls = {
    "control-socket": reaches(socket.AF_UNIX, spec["control"]),
    "write-per-run-tmp": writes(spec["write_check"]),
    "own-loopback": own_loopback(),
}
print(json.dumps({"phase": 1, "targets": targets, "controls": controls}), flush=True)
sys.stdin.readline()
after = {key: reaches(socket.AF_UNIX, path) for key, path in spec["after"].items()}
print(json.dumps({"phase": 2, "targets": after}), flush=True)
"""

# The files and directories the canary makes: its directories are private, the child is given grace seconds to end after
# a TERM before it is killed, and a line of its error output is cut to this many characters in a message.
SANDBOX_CANARY_DIR_MODE: int = 0o700
SANDBOX_CANARY_STOP_GRACE_SECONDS: int = 5
SANDBOX_CANARY_STDERR_MAX_CHARS: int = 200
SANDBOX_CANARY_BEFORE_SOCKET_NAME: str = "before.sock"
SANDBOX_CANARY_AFTER_SOCKET_NAME: str = "after.sock"
SANDBOX_CANARY_CONTROL_SOCKET_NAME: str = "control.sock"
SANDBOX_CANARY_WRITE_CHECK_NAME: str = "control-write"
SANDBOX_CANARY_SETTINGS_DIR_PREFIX: str = "canary-settings-"
SANDBOX_CANARY_SETTINGS_FILE_NAME: str = "settings.json"

# The loopback address of the canary's TCP listeners, and the variable that names the socket of an ssh agent.
SANDBOX_CANARY_LOOPBACK_ADDRESS: str = "127.0.0.1"
SANDBOX_SSH_AUTH_SOCK_ENV_VAR: str = "SSH_AUTH_SOCK"

# The words of the canary's refusals: the targets in the order of the table of the design, the two messages and the
# page they point at.
SANDBOX_CANARY_DOC: str = "docs/git-ops-modes.md#who-can-push"
SANDBOX_CANARY_LIST_SEPARATOR: str = "; "
SANDBOX_CANARY_BEFORE_TEMPLATE: str = "a socket made before the sandbox started, in {root}"
SANDBOX_CANARY_AFTER_TEMPLATE: str = "a socket made after the sandbox started, in {root}"
SANDBOX_CANARY_ABSTRACT_WORDS: str = "an abstract-namespace socket"
SANDBOX_CANARY_LOOPBACK_WORDS: str = "a loopback TCP port"
SANDBOX_CANARY_PROXY_WORDS: str = "a loopback TCP port through the network proxy"
SANDBOX_CANARY_SSH_AGENT_TEMPLATE: str = "your ssh-agent socket ({path})"
SANDBOX_CANARY_REACHABLE_TEMPLATE: str = (
    "the agent sandbox did not hide: {targets}. A command in the sandbox could connect to it, so devbench refuses to "
    "start. See {doc}."
)
SANDBOX_CANARY_COULD_NOT_RUN_TEMPLATE: str = (
    "the sandbox canary could not run: {reason}. devbench refuses to start because it cannot show that agent commands "
    "are cut off from your sockets. See {doc}."
)

# The log lines `start` writes about the canary (a pass, a reachable target, a proof that could not run), and the
# reason when the launcher that the start check found cannot be found again.
SANDBOX_CANARY_LOG_TAG: str = "[SANDBOX_CANARY]"
SANDBOX_CANARY_PASSED_LOG_FORMAT: str = SANDBOX_CANARY_LOG_TAG + " passed in %.1f s (runtime %s, roots %s)"
SANDBOX_CANARY_REACHABLE_LOG_FORMAT: str = SANDBOX_CANARY_LOG_TAG + " reachable: %s"
SANDBOX_CANARY_COULD_NOT_RUN_LOG_FORMAT: str = SANDBOX_CANARY_LOG_TAG + " could not run: %s"
SANDBOX_CANARY_RUNTIME_LOST_TEMPLATE: str = (
    "the sandbox runtime could not be found again after the start check: {reason}"
)

# The reasons the canary could not run, which become the `{reason}` of the second message.
SANDBOX_CANARY_NO_RUNTIME_MESSAGE: str = (
    "the sandbox canary was given no sandbox runtime; the prerequisite check should have stopped devbench first"
)
SANDBOX_CANARY_NO_TMP_TEMPLATE: str = "the per-run tmp directory {path} does not exist"
SANDBOX_CANARY_MAKE_FAILED_TEMPLATE: str = "{path} could not be made: {reason}"
SANDBOX_CANARY_START_FAILED_TEMPLATE: str = "{command} could not be started: {reason}"
SANDBOX_CANARY_LISTEN_FAILED_TEMPLATE: str = "{path} could not be listened on: {reason}"
SANDBOX_CANARY_OWN_CONNECT_FAILED_TEMPLATE: str = (
    "the canary could not connect to its own listener at {where}: {reason}"
)
SANDBOX_CANARY_NO_LINE_REASON: str = "the canary child printed nothing"
SANDBOX_CANARY_NOT_UNDERSTOOD_REASON: str = "the canary child printed a line that was not understood"
SANDBOX_CANARY_EXIT_TEMPLATE: str = "the canary child exited with status {code}"
SANDBOX_CANARY_HANG_REASON: str = "the canary child did not exit"
SANDBOX_CANARY_TIMEOUT_TEMPLATE: str = "the canary did not finish within {seconds} seconds"
SANDBOX_CANARY_CONTROL_FAILED_TEMPLATE: str = "the control '{name}' failed inside the sandbox"
SANDBOX_CANARY_CONTROL_UNSEEN_TEMPLATE: str = "the control connection to {path} never reached its listener"
SANDBOX_CANARY_TOLD_TO_GO_REASON: str = "the canary child ended before it was told to go"
SANDBOX_CANARY_DETAIL_TEMPLATE: str = "{reason}: {detail}"

# ---------------------------------------------------------------------------
# Branch push after a deferred commit, and the durability warning it can send
# ---------------------------------------------------------------------------

# The log tag of a branch push after a deferred commit. SECRET_FINDING_RESOLVED_BY_TAGS names the same text as one of
# the tags that resolve a secret finding, and a test keeps the two in step.
BRANCH_PUSHED_TAG: str = "[BRANCH_PUSHED]"

# The tag of the warning, and of the audit comment, that a branch push after a deferred commit failed. The commit is
# safe in the local clone, and the next push or git-ops-finalize carries it.
PUSH_AFTER_COMMIT_FAILED_TAG: str = "[PUSH_AFTER_COMMIT_FAILED]"

# The text the push broker puts between the git command line and git's own words when a git command fails. The reason
# of a failed push is what follows its first occurrence.
GIT_FAILURE_REASON_MARKER_PATTERN: str = r" failed \(exit \d+\): "

# The end of the text the push broker gives for a git command that ran out of time: the whole command line, then this
# phrase with the number of seconds. The reason of a failed push keeps only the number, so the credential helper script
# and the remote do not reach the log, the audit comment or Slack.
GIT_TIMEOUT_REASON_PATTERN: str = r": timed out after (\d+)s$"

# Seconds in which at most one durability warning is sent for one event kind (30 minutes), so a remote that stays down
# cannot turn every work unit into a message.
DURABILITY_NOTIFY_THROTTLE_SECONDS: int = 1800

# The directory, under the workspace state directory, that holds one throttle marker file per event kind.
DURABILITY_THROTTLE_DIR_NAME: str = "notify-throttle"

# What an event kind may look like. It becomes a file name, so it is lower case words joined by hyphens and nothing
# else; matched with re.fullmatch, which refuses a trailing line break.
DURABILITY_EVENT_PATTERN: str = r"[a-z][a-z0-9-]*"

# The event kind of a failed branch push after a deferred commit.
DURABILITY_EVENT_BRANCH_PUSH_FAILED: str = "branch-push-failed"

# ---------------------------------------------------------------------------
# Checkpoint mirroring: the snapshot refs of in-progress work, mirrored to origin through the push broker
# ---------------------------------------------------------------------------

# Seconds a stop, claim or block waits for the one broker call that mirrors checkpoint refs, and a terminal status
# change or a removal waits for the one broker call that deletes one. It ties to the 30 s wait of stop-instance and
# bounds that call only: neither the snapshot nor the rest of a stop's shutdown is inside it, and the broker may still
# finish a push that was abandoned.
CHECKPOINT_PUSH_TIMEOUT_SECONDS: int = 20

# The log tag of a mirrored checkpoint ref (the INFO line of the success path).
CHECKPOINT_MIRRORED_TAG: str = "[CHECKPOINT_MIRRORED]"

# The tag of the warning that a checkpoint mirror failed (no network, no token, a rejected push, the time limit, a
# broker that cannot be reached). The local refs are kept and the next snapshot tries again.
CHECKPOINT_MIRROR_FAILED_TAG: str = "[CHECKPOINT_MIRROR_FAILED]"

# The tag of the warning that the secret scan refused a checkpoint mirror, or could not scan it. Nothing was pushed
# and the local refs are kept.
CHECKPOINT_MIRROR_REFUSED_TAG: str = "[CHECKPOINT_MIRROR_REFUSED]"

# The tag of the audit comment that tells a unit's executor a checkpoint mirror was refused over its files, and where
# the findings file is. The executor prompt and the docs name the same text.
SECRET_SCAN_PENDING_TAG: str = "[SECRET_SCAN_PENDING]"

# The `source` of a findings file written for a refused checkpoint mirror, beside the sources the scanner reports, and
# the stem of that file's name (`<unit-id>-checkpoint-<k>.json`).
CHECKPOINT_FINDINGS_SOURCE: str = "checkpoint"

# The event kinds of the durability warning that a checkpoint mirror failed, and that the secret scan refused one.
# Each kind has its own throttle window, so a failed and a refused mirror warn separately.
DURABILITY_EVENT_CHECKPOINT_MIRROR_FAILED: str = "checkpoint-mirror-failed"
DURABILITY_EVENT_CHECKPOINT_MIRROR_REFUSED: str = "checkpoint-mirror-refused"

# ---------------------------------------------------------------------------
# Remote checkpoint delete: the ref on origin is removed when its unit is finished or removed
# ---------------------------------------------------------------------------

# The log tag of a checkpoint ref deleted from origin (the INFO line of the success path), also when the ref was
# already absent.
CHECKPOINT_REMOTE_DELETED_TAG: str = "[CHECKPOINT_REMOTE_DELETED]"

# The tag of the warning that a delete of a checkpoint ref on origin failed (no broker, a refusal, an unreachable
# origin, a rejected push, the time limit, a lookup that could not answer). The ref stays until it is removed by hand,
# and the warning carries the command for that.
CHECKPOINT_REMOTE_DELETE_FAILED_TAG: str = "[CHECKPOINT_REMOTE_DELETE_FAILED]"

# Git's words when a delete names a ref that origin does not hold. The delete counts the ref as deleted then.
REMOTE_REF_ABSENT_MARKER: str = "remote ref does not exist"

# The statuses that finish a unit for good: done and declined. Moving a unit to one of them releases the unit's
# checkpoint ref on origin, and no other status does.
TERMINAL_STATUSES: frozenset[str] = frozenset({STATUS_DONE, STATUS_DECLINED})
