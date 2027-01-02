"""AC-10 and AC-11: the pages, the schema text and the skills say that deferred mode pushes after each commit.

``defer_pr`` used to mean "commit locally, push at finalize". It now defers only the pull request, and
``git_ops.push_after_commit`` turns the push off. Every page that described the old behavior says the new one, each
fact has one home (``docs/git-ops-modes.md``, ``### Branch pushes in deferred mode``), and the other pages state it in
one line and link there. Each test reads the live file, so a page that drifts back fails here.
"""

from __future__ import annotations

import inspect
import json
import re
from pathlib import Path

import pytest
from test_config_loader import (
    DEFER_PR_SCHEMA_DESCRIPTION,
    PUSH_AFTER_COMMIT_SCHEMA_DESCRIPTION,
    PUSH_CHECKPOINTS_SCHEMA_DESCRIPTION,
)
from test_docs.test_secret_scan_docs import _github_anchor, _section

from devbench.config_loader import GitOpsConfig, load_runtime_config

REPO_ROOT = Path(__file__).resolve().parents[2]
SUBSECTION = "### Branch pushes in deferred mode"
SUBSECTION_ANCHOR = _github_anchor(SUBSECTION)
SUBSECTION_LINK = f"git-ops-modes.md#{SUBSECTION_ANCHOR}"
CHECKPOINT_SECTION = "## Checkpoint refs on origin"
CHECKPOINT_ANCHOR = _github_anchor(CHECKPOINT_SECTION)
CHECKPOINT_LINK = f"git-ops-modes.md#{CHECKPOINT_ANCHOR}"
RECOVERY_MARKER = "<!-- checkpoint-recovery-procedure -->"
RECOVERY_BLOCK = [
    "git clone <origin-url> <dir>",
    "git -C <dir> fetch origin '+refs/devbench/checkpoint/*:refs/devbench/checkpoint/*'",
    "git -C <dir> switch -c <branch> refs/devbench/checkpoint/<unit-id>~1",
    "git -C <dir> restore --source=refs/devbench/checkpoint/<unit-id> --worktree -- .",
    "git -C <dir> status --short",
]
GIT_OPS_MODES = "docs/git-ops-modes.md"
ARCHITECTURE = "docs/architecture.md"
CLI_REFERENCE = "docs/cli-reference.md"
YAML_REFERENCE = "docs/devbench-yaml-reference.md"
BACKLOG_CONTRACT = "docs/backlog-contract.md"
ORCHESTRATE_SKILL = "plugin/devbench-orchestrate/skills/orchestrate/SKILL.md"
CONFIGURE_SKILL = "plugin-authoring/devbench-authoring/skills/configure-devbench/SKILL.md"
SKILL_PAGE = "docs/skills/configure-devbench.md"
SLACK_PAGE = "docs/slack-notifications.md"
STALE_PHRASES = (
    "(no push, no PR)",
    "commits locally only (no push, no PR",
    "runs `commit_local()` only -- no push, no PR",
    "(no push, no PR, no merge)",
    "commits stay local until",
)
STALE_PHRASE_DIRECTORIES = ("docs", "plugin", "plugin-authoring", "examples")
STALE_PHRASE_FILES = ("README.md", "sample-config.yaml")
DEFAULT_SEMANTICS_TABLE = "\n".join(
    [
        "| Case | Required behavior |",
        "|---|---|",
        "| Key absent | the documented default applies, with no behavioral difference "
        "from writing the default explicitly |",
        "| Key present | honored |",
        "| An environment override exists for the key | env > YAML > default. Each key's "
        "description says whether an override exists; most `git_ops` keys have none |",
        "| A per-repo override exists for the key | `repos.<org/repo>.<key>` > top-level > default |",
        "| Another key forces the value (for example `local_only: true`) | absent "
        "resolves to the forced value; an explicit contradicting value fails the load "
        "with a message naming both keys |",
        "| Operator writes the key for the first time | never a load error. The schema "
        "sets `additionalProperties: false` at the root and in `git_ops`, so the schema "
        "entry lands in the same change as the dataclass field |",
    ]
)


def _read(relative: str) -> str:
    return (REPO_ROOT / relative).read_text(encoding="utf-8")


def _one_line(text: str) -> str:
    """The text with every run of whitespace, line breaks included, collapsed to one space."""
    return " ".join(text.split())


def _text_files(directory: str) -> list[Path]:
    return [path for path in (REPO_ROOT / directory).rglob("*") if path.is_file() and path.suffix in {".md", ".yaml"}]


@pytest.mark.unit
class TestPushAfterCommitDocs:
    """The documentation of ``git_ops.push_after_commit`` and of the narrowed ``defer_pr`` contract."""

    def test_the_yaml_reference_orders_precedence_then_default_semantics_then_the_top_level_fields(self) -> None:
        text = _read(YAML_REFERENCE)
        headings = [line for line in text.splitlines() if line.startswith("## ")]

        order = [
            headings.index("## Value resolution precedence"),
            headings.index("## Default semantics for new and changed keys"),
            headings.index("## Top-level fields"),
        ]

        assert order == sorted(order)
        assert order[1] == order[0] + 1
        assert order[2] == order[1] + 1

    def test_the_default_semantics_section_has_the_sentence_the_six_cases_and_the_two_test_rule(self) -> None:
        section = _section(_read(YAML_REFERENCE), "## Default semantics for new and changed keys")

        assert (
            "**An operator who has never heard of a key gets its documented default. "
            "An operator who sets it gets what they set.**"
        ) in section
        assert DEFAULT_SEMANTICS_TABLE in section
        assert "**Tests owed by every new key and every changed shipped default:**" in section
        assert '"Point of use" means the value the code actually reads' in _one_line(section)

    def test_the_precedence_list_says_the_environment_layer_applies_only_where_a_key_has_an_override(self) -> None:
        section = _section(_read(YAML_REFERENCE), "## Value resolution precedence")

        assert (
            "1. Environment variable override, for the keys that have one (applied by `src/devbench/config.py`"
            in section
        )
        assert (
            "The environment layer applies only where a key has an override. "
            "Each key's description says whether one exists."
        ) in _one_line(section)

    def test_the_yaml_reference_git_ops_block_lists_the_key_and_says_it_has_no_override(self) -> None:
        section = _section(_read(YAML_REFERENCE), "## `git_ops:` -- git workflow settings")
        text = _one_line(section)

        assert (
            "defer_pr: false               # requires single_branch; defers only the PR to git-ops-finalize" in section
        )
        assert "(the branch is pushed after each commit)" in section
        assert "push_after_commit: true       # push the shared branch after each deferred commit" in section
        assert "local_only: false             # no origin remote: nothing is pushed, no PR" in section
        assert (
            "isolate_worktrees: false      # one git worktree per work unit (exclusive with single_branch)" in section
        )
        assert (
            "`push_after_commit` has no environment override and no per-repo override. It applies only to the "
            "defer-PR commit path; modes that open a PR per unit push regardless."
        ) in text
        assert f"[Branch pushes in deferred mode]({SUBSECTION_LINK})" in text

    def test_the_yaml_reference_says_the_branch_push_warning_is_not_an_event(self) -> None:
        section = _one_line(
            _section(_read(YAML_REFERENCE), "## `notifications:` -- operator-facing Slack / webhook pings")
        )

        assert (
            "The `git-ops` branch-push warning is not an event and has no key under `events:`; it is sent when "
            "`enabled` is true and a Slack webhook is set."
        ) in section
        assert "[Durability warnings](slack-notifications.md#durability-warnings)" in section

    def test_the_schema_descriptions_of_defer_pr_and_push_after_commit_are_the_ruled_text(self) -> None:
        schema = json.loads(_read("src/devbench/config-schema.json"))
        properties = schema["properties"]["git_ops"]["properties"]

        assert properties["defer_pr"]["description"] == DEFER_PR_SCHEMA_DESCRIPTION
        assert properties["push_after_commit"]["description"] == PUSH_AFTER_COMMIT_SCHEMA_DESCRIPTION

    def test_the_defer_pr_texts_no_longer_say_that_nothing_is_pushed(self) -> None:
        docstring = inspect.getdoc(GitOpsConfig) or ""
        defer_pr_entry = docstring.partition("defer_pr:")[2].partition("push_after_commit:")[0]

        for text in (DEFER_PR_SCHEMA_DESCRIPTION, defer_pr_entry):
            assert text
            assert "no push" not in text
            assert "does not push" not in text
        assert "unless ``push_after_commit`` is ``False``" in _one_line(defer_pr_entry)

    def test_the_subsection_sits_under_the_defer_pr_heading_before_the_ci_watching_heading(self) -> None:
        headings = [line for line in _read(GIT_OPS_MODES).splitlines() if line.startswith("#")]
        parent = headings.index("## Single-branch + defer-PR mode")

        assert headings[parent + 1] == SUBSECTION
        assert headings[parent + 2] == "### Post-finalize CI watching and failure resolution"

    def test_the_subsection_states_the_json_line_the_failure_route_and_how_to_keep_the_branch_local(self) -> None:
        section = _one_line(_section(_read(GIT_OPS_MODES), SUBSECTION))

        assert '{"unit_id": "E1-F1-S1-T1", "mode": "deferred", "branch": "feat/batch", "push": "ok"}' in section
        assert "`push` is `ok` (pushed, or already up to date), `failed` (see below) or `off`" in section
        assert (
            "it logs `[PUSH_AFTER_COMMIT_FAILED]` with the unit, the branch and git's reason (never the token)"
            in section
        )
        assert "appends the same words as an audit comment before `[COMMIT_DEFERRED]`" in section
        assert 'prints `"push": "failed"` and exits 0' in section
        assert (
            "This is one of two places where a command that cannot reach the broker does not exit 1; the other is "
            "the checkpoint refs on `origin`, where a mirror or a delete that cannot reach the broker logs a warning "
            f"instead (see [Checkpoint refs on origin](#{CHECKPOINT_ANCHOR}) and "
            "[Checkpoint ref lifecycle](#checkpoint-ref-lifecycle))."
        ) in section
        assert "**Keeping the branch local.** Set `git_ops.push_after_commit: false`" in section
        assert "**Outside an agent session.**" in section
        assert "(see [Who can push](#who-can-push))" in section

    def test_the_defer_pr_section_and_the_at_a_glance_row_say_the_branch_is_pushed(self) -> None:
        text = _read(GIT_OPS_MODES)
        section = _one_line(_section(text, "## Single-branch + defer-PR mode"))

        assert "No (one batch PR; the branch is pushed after each commit)" in text
        assert ("Every work unit commits to the same branch via `commit_local()` and pushes it (no PR).") in section
        assert "it pushes anything the remote still lacks" in section

    def test_who_can_push_names_the_two_exceptions_to_the_broker_rule(self) -> None:
        section = _one_line(_section(_read(GIT_OPS_MODES), "### Who can push"))

        assert (
            "The two exceptions are the branch push after a deferred commit, which warns instead "
            f"(see [Branch pushes in deferred mode](#{SUBSECTION_ANCHOR})), and the checkpoint refs on origin: a "
            "mirror or a delete that fails logs a warning and never stops a claim, a stop, a block or a terminal "
            f"transition (see [Checkpoint refs on origin](#{CHECKPOINT_ANCHOR}) and "
            "[Checkpoint ref lifecycle](#checkpoint-ref-lifecycle))."
        ) in section

    def test_the_local_only_bullet_says_the_push_toggle_resolves_to_false(self) -> None:
        section = _one_line(_section(_read(GIT_OPS_MODES), "## Local-only mode"))

        assert "no push (`push_after_commit` resolves to `false` under `local_only`), no PR, no CI wait" in section

    @pytest.mark.parametrize("phrase", STALE_PHRASES)
    def test_no_page_skill_or_example_keeps_a_stale_phrase(self, phrase: str) -> None:
        paths = [path for directory in STALE_PHRASE_DIRECTORIES for path in _text_files(directory)]
        paths += [REPO_ROOT / name for name in STALE_PHRASE_FILES]

        holding = [str(path.relative_to(REPO_ROOT)) for path in paths if phrase in path.read_text(encoding="utf-8")]

        assert holding == []

    @pytest.mark.parametrize("relative", [BACKLOG_CONTRACT, ORCHESTRATE_SKILL])
    def test_the_no_output_wording_no_longer_says_that_nothing_is_pushed(self, relative: str) -> None:
        text = _read(relative)

        assert "no commit, push, PR" not in text
        assert "no commit, PR, CI wait, or merge of its own" in text

    def test_the_backlog_contract_adds_the_pending_push_paragraph_before_the_absent_section_paragraph(self) -> None:
        text = _read(BACKLOG_CONTRACT)
        paragraph = (
            "In deferred mode (`git_ops.defer_pr: true`) a pending branch push still runs for such a Task, unless "
            "`git_ops.push_after_commit` is `false`; see [Branch pushes in deferred mode]"
            f"({SUBSECTION_LINK})."
        )

        flat = _one_line(text)

        assert paragraph in flat
        assert flat.index(paragraph) < flat.index("Because an absent section resolves to `commit`")
        assert (
            "| `none` | git-ops completes the Task with no commit, PR, CI wait, or merge of its own. "
            "The Task records its evidence in `## Comments`. |"
        ) in text

    def test_orchestrate_step_eight_says_it_pushes_and_gives_the_exit_zero_text(self) -> None:
        text = _read(ORCHESTRATE_SKILL)

        assert (
            "commits and pushes the shared branch (no PR, no merge; `git_ops.push_after_commit: false` keeps it" in text
        )
        assert "identical to single-branch + defer-PR except that nothing is pushed" in text
        assert (
            "`0`: PR merged (or commit landed in deferred mode (pushed unless the push failed or is off)). "
            "Continue to step 9."
        ) in text
        assert "a pending branch push still runs unless `push_after_commit: false`" in text

    def test_the_configure_skill_asks_for_the_key_and_rejects_true_with_local_only(self) -> None:
        step = _section(_read(CONFIGURE_SKILL), "## Step 7 -- git_ops section")
        flat = _one_line(step)

        assert "push_after_commit -- When true, git-ops pushes the branch after each commit in defer_pr mode" in flat
        assert "Resolves to false under local_only. [true/false, default: true]" in flat
        assert "defer_pr -- When true, git-ops defers only the PR to git-ops-finalize" in flat
        assert (
            "`push_after_commit: true` (written explicitly) is incompatible with `local_only: true`. Reject with: "
            '> "[INVALID] push_after_commit: true is incompatible with local_only: true. Re-enter."'
        ) in flat
        summary = _one_line(_read(CONFIGURE_SKILL))
        assert (
            "git_ops: single_branch=<value>, defer_pr=<value>, push_after_commit=<value>, "
            "auto_finalize=<value>, auto_merge=<value>"
        ) in summary

    def test_the_skill_page_lists_the_key_and_the_row_that_keeps_the_branch_local(self) -> None:
        text = _read(SKILL_PAGE)

        assert "`single_branch`, `defer_pr`, `push_after_commit`, `auto_finalize`" in _one_line(text)
        assert "| Keep the branch local until finalize | `git_ops.push_after_commit: false` |" in text
        assert "| PR opened only at backlog completion | `git_ops.defer_pr: true` |" in text

    def test_the_sample_config_carries_the_key_at_its_default_and_still_loads(self) -> None:
        path = REPO_ROOT / "sample-config.yaml"

        loaded = load_runtime_config(path, {})

        assert re.search(r"^  push_after_commit: true$", path.read_text(encoding="utf-8"), re.MULTILINE)
        assert loaded.git_ops.push_after_commit is True

    def test_the_example_config_and_readme_say_the_branch_is_pushed_after_each_commit(self) -> None:
        root = "examples/backlogs/brownfield/multi-repo_single-pr_no-merge"

        assert "# Defer-PR: the branch is pushed after each commit; git-ops-finalize creates the PR." in _read(
            f"{root}/before/backlog/config/devbench.yaml"
        )
        assert "`defer_pr: true` defers only the PR to `git-ops-finalize`; the branch is pushed after each commit." in (
            _read(f"{root}/README.md")
        )

    def test_the_other_pages_state_the_change_in_one_line_and_link_to_the_subsection(self) -> None:
        architecture = _read("docs/architecture.md")
        modes = _read("docs/execution-modes.md")
        cli_reference = _read("docs/cli-reference.md")

        assert "Per work unit, after the deferred commit (unless `push_after_commit: false`)" in architecture
        assert (
            f"commits and pushes the shared branch (no PR); see [git-ops-modes.md]({SUBSECTION_LINK})" in architecture
        )
        assert "This pushes anything `origin` still lacks, creates the single PR, and waits for CI." in architecture
        assert "Commit and push the shared branch (no PR, no merge; see git-ops-modes.md)" in modes
        flat = _one_line(cli_reference)
        assert (
            'commits and pushes the shared branch (no PR; the JSON line carries `"push": "ok" | "failed" | "off"`'
            in flat
        )
        assert (
            "| 0 | PR merged (or commit landed in deferred mode: pushed unless the push failed or is off). |"
            in cli_reference
        )
        assert "`git_ops.push_after_commit` has no environment override (YAML > default)." in flat
        assert "create one PR for every accumulated commit, pushing anything `origin` still lacks" in flat
        for text in (architecture, cli_reference):
            assert SUBSECTION_LINK in text

    def test_the_slack_page_has_a_durability_warnings_section_after_the_event_reference(self) -> None:
        text = _read(SLACK_PAGE)
        headings = [line for line in text.splitlines() if line.startswith("## ")]
        section = _section(text, "## Durability warnings")
        flat = _one_line(section)

        assert headings.index("## Durability warnings") == headings.index("## Event reference") + 1
        assert "Durability warnings" not in _section(text, "## Event reference")
        assert "no toggle under `notifications.events`" in flat
        assert "`notifications.enabled` is `true`" in flat
        assert "at most one warning goes out per event kind in any 30 minutes" in flat.lower()
        assert "`.devbench/notify-throttle/`" in flat
        assert "best effort" in flat
        assert "http" not in section

    def test_the_marker_is_written_after_a_send_was_tried_whether_or_not_the_post_arrived(self) -> None:
        from devbench import notifications

        flat = _one_line(_section(_read(SLACK_PAGE), "## Durability warnings"))
        docstring = _one_line(inspect.getdoc(notifications.notify_durability_degraded) or "")

        assert "The marker is written after a send was tried, whether or not the post arrived" in flat
        assert "When notifications are off or no webhook is set, nothing is tried and no marker is written" in flat
        assert "an endpoint was tried, whether or not the post arrived" in docstring
        for text in (flat, docstring):
            assert "does not silence the next one" not in text

    def test_the_durability_section_says_the_marker_is_advisory_and_the_switch_check_does_not_apply(self) -> None:
        flat = _one_line(_section(_read(SLACK_PAGE), "## Durability warnings"))

        assert "the check of three switches under Troubleshooting does not apply to it" in flat
        assert "The marker is advisory: anything that can write the workspace can write it" in flat
        assert "The log line and the audit comment of a failed push are not throttled" in flat


def recovery_block_lines(page: str) -> list[str]:
    """The lines of the fenced ``bash`` block that directly follows the recovery marker of *page*.

    The recovery test of the integration suite extracts the procedure through this function, so the documented lines
    and the lines that run are one text. It fails with a message that names what is wrong when the marker is missing
    or repeated, or the block is not a fenced ``bash`` block.
    """
    lines = page.splitlines()
    markers = [index for index, line in enumerate(lines) if line == RECOVERY_MARKER]
    assert len(markers) == 1, f"the recovery marker {RECOVERY_MARKER!r} must occur exactly once, found {len(markers)}"
    fence = lines[markers[0] + 1]
    assert fence == "```bash", f"the line after the recovery marker must open a bash fence, found {fence!r}"
    end = lines.index("```", markers[0] + 2)
    return lines[markers[0] + 2 : end]


@pytest.mark.unit
class TestCheckpointRefsDocs:
    """The documentation of ``git_ops.push_checkpoints`` and of the checkpoint mirror (spec 2 FR-12, AC-22, AC-23)."""

    def test_the_new_section_sits_between_the_isolation_section_and_the_decision_tree_with_its_three_subsections(
        self,
    ) -> None:
        text = _read(GIT_OPS_MODES)
        headings = [line for line in text.splitlines() if line.startswith("## ")]
        start = headings.index("## Checkout isolation and interrupted work")

        assert headings[start : start + 3] == [
            "## Checkout isolation and interrupted work",
            CHECKPOINT_SECTION,
            "## Decision tree",
        ]
        subheadings = [line for line in _section(text, CHECKPOINT_SECTION).splitlines() if line.startswith("### ")]
        assert subheadings == [
            "### Exposure",
            "### Recovering work in a fresh clone",
            "### Checkpoint ref lifecycle",
        ]

    def test_the_recovery_marker_is_followed_by_a_fence_of_exactly_the_five_lines(self) -> None:
        assert recovery_block_lines(_read(GIT_OPS_MODES)) == RECOVERY_BLOCK

    def test_the_failure_table_has_its_four_rows_and_the_prose_after_the_block_its_two_facts(self) -> None:
        section = _section(_read(GIT_OPS_MODES), "### Recovering work in a fresh clone")
        rows = [line for line in section.splitlines() if line.startswith("| ") and not line.startswith("| Symptom")]

        assert [row.split(" | ")[0].removeprefix("| ") for row in rows] == [
            "`git ls-remote origin 'refs/devbench/checkpoint/<unit-id>'` prints nothing",
            '`switch` fails with "invalid reference"',
            "`switch` fails because `<branch>` exists",
            "The ref was written by an earlier release (stash-shaped)",
        ]
        flat = _one_line(section)
        assert "or deleted at a terminal state" in flat
        assert "if the backlog copy shows the unit `in-progress`, run `devbench set-status <id> in-queue` first" in flat
        assert "Losing the workspace itself (`backlog/`) is out of scope." in flat
        assert "`git clone` does not fetch `refs/devbench/*`, so the second line asks for them." in flat

    def test_the_exposure_subsection_names_every_limit_and_both_toggles(self) -> None:
        flat = _one_line(_section(_read(GIT_OPS_MODES), "### Exposure"))

        for needle in (
            "including untracked files that `.gitignore` does not exclude",
            "every unpushed commit below it is uploaded with it",
            "On a public repository anyone can read the ref and those commits.",
            "deletion is not erasure",
            "An untracked ignored file is never uploaded; a file you staged with `git add -f`, or that is tracked, is "
            "uploaded with the snapshot whatever the ignore rules say.",
            "set `git_ops.push_checkpoints: false`",
            "set `git_ops.push_after_commit: false` as well and do not run `git-ops-finalize`",
            "Turning the key off does not remove refs that are already on `origin`.",
        ):
            assert needle in flat, needle

    def test_the_section_says_when_a_snapshot_is_taken_and_that_block_time_needs_a_local_path_line(self) -> None:
        flat = _one_line(_section(_read(GIT_OPS_MODES), CHECKPOINT_SECTION))

        assert "the snapshot comes first, the unit goes back to `in-queue`, and the mirror comes last" in flat
        assert (
            "The block-time snapshot needs the unit file to name its checkout with a `- **Local path:**` line; a unit "
            "file without that line is neither quarantined nor checkpointed at block time."
        ) in flat
        assert (
            "It also needs a `- **Repo:**` line that names a configured repository: without one the residue is "
            "quarantined but not snapshotted."
        ) in flat
        assert (
            "Each unit that owns a displaced path gets its own ref; residue that no unit declares is stashed without a "
            "snapshot, unless it sits in the same tree as a unit's work, which the snapshot holds whole."
        ) in flat
        assert "A clean tree writes no ref." in flat
        assert (
            "An untracked ignored file, such as `.env`, is never in it; a file you staged with `git add -f`, or one "
            "that is tracked, is in it whatever the ignore rules say."
        ) in flat
        assert (
            "every ref points at the same commit, so recovering one unit's ref restores the other units' files too"
        ) in flat
        assert (
            "Refs written by an earlier release (stash-shaped, local only) are never pushed retroactively; only a "
            "snapshot written after the upgrade is mirrored."
        ) in flat
        assert "0.6.0" not in flat

    def test_the_mirroring_paragraph_bounds_one_broker_call_and_not_the_stop(self) -> None:
        flat = _one_line(_section(_read(GIT_OPS_MODES), CHECKPOINT_SECTION))

        assert "The broker call is abandoned after 20 seconds." in flat
        assert "Taking the snapshot is not part of that bound" in flat
        assert "a stop has shutdown work of its own (closing the Docker proxy, for one, is bounded separately)" in flat
        assert "A mirror that succeeds logs `[CHECKPOINT_MIRRORED]` with the unit ids." in flat
        assert "so a stop can take longer than the 30-second wait of `devbench stop-instance`" in flat
        assert (
            "uploads only `refs/devbench/checkpoint/*`: never a branch, a tag, or a forced update of anything else"
            in flat
        )

    def test_the_failed_and_refused_paragraphs_name_their_tags_and_the_rule_for_a_refused_request(self) -> None:
        flat = _one_line(_section(_read(GIT_OPS_MODES), CHECKPOINT_SECTION))

        assert "devbench logs `[CHECKPOINT_MIRROR_FAILED]` with the unit ids and git's reason (never the token)" in flat
        assert "a failed mirror never fails a stop, a claim or a block" in flat
        assert (
            "This is the second place where a command that cannot reach the broker does not exit 1; the first is "
            f"[Branch pushes in deferred mode](#{SUBSECTION_ANCHOR})."
        ) in flat
        assert (
            "A request the broker itself refuses (`[BROKER_REFUSED]`) is also a warning here, unlike the branch push, "
            "where it exits 1."
        ) in flat
        assert (
            "If the scan itself runs past the 20 seconds, a secret it finds afterwards is not reported to the unit: "
            "that mirror is logged as failed with the time limit as its reason, nothing is pushed, and the next "
            "snapshot tries again."
        ) in flat
        assert "nothing is pushed and devbench logs `[CHECKPOINT_MIRROR_REFUSED]`" in flat
        assert (
            "`.devbench/secret-findings/<unit-id>-checkpoint-<k>.json` (rule, file, line and commit, never the value)"
            in flat
        )
        assert "appends a `[SECRET_SCAN_PENDING]` comment to each unit that owns an affected file" in flat
        assert "go to every unit the snapshot covers" in flat

    def test_layer_one_the_branch_paragraph_and_the_guarded_list_point_at_the_mirror(self) -> None:
        text = _read(GIT_OPS_MODES)
        isolation = _one_line(_section(text, "## Checkout isolation and interrupted work"))
        keeping = _one_line(_section(text, SUBSECTION))
        local_only = _one_line(_section(text, "## Local-only mode"))
        glance = _one_line(_section(text, "## At a glance"))

        assert (
            "With `git_ops.push_checkpoints` on (the default) the ref is also mirrored to `origin`, so the work can be "
            f"recovered in a fresh clone; see [Checkpoint refs on origin](#{CHECKPOINT_ANCHOR})."
        ) in isolation
        assert (
            "To keep unpushed work off `origin` entirely, set `git_ops.push_checkpoints: false` as well: a checkpoint "
            f"ref carries the unpushed commits below it (see [Checkpoint refs on origin](#{CHECKPOINT_ANCHOR}))."
        ) in keeping
        assert "`rebase_and_force_push` and `mirror_checkpoints` are guarded" in local_only
        assert (
            "`local_only: true` + an explicit `git_ops.push_after_commit: true` or `git_ops.push_checkpoints: true` -- "
            "a local-only repo has no remote to push to or mirror to; each key resolves to `false` under `local_only`, "
            "and only an explicit `true` is rejected."
        ) in glance

    def test_the_secret_scan_section_names_both_upload_methods_and_has_a_row_for_the_mirror(self) -> None:
        section = _section(_read(GIT_OPS_MODES), "## Secret scan before every push")

        assert (
            "Two methods of `GitOpsService` ask for an upload, and each asks the push broker for a typed request, "
            "never a `git push` argument list: `_push` (a `branch`, `tag` or `lease` push of one named ref) and "
            "`mirror_checkpoints` (the checkpoint refs of the unit ids it is given, and nothing else)."
        ) in _one_line(section)
        assert "is the only method that asks for an upload" not in _one_line(section)
        rows = [line for line in section.splitlines() if line.startswith("| A checkpoint mirror")]
        assert rows == [
            "| A checkpoint mirror (`mirror_checkpoints`) | The snapshot commit and every unpushed commit below it, "
            "plus all of their commit messages. The broker scans them in its staging repository and the caller makes "
            "no scan of its own. A finding, a merge commit among the unpushed commits, or a scanner that is missing "
            "or cannot be trusted refuses the mirror: see [Checkpoint refs on origin](#checkpoint-refs-on-origin). |"
        ]

    def test_the_architecture_page_names_the_caller_and_the_exceptions_to_the_request_budget(self) -> None:
        text = _read(ARCHITECTURE)

        assert (
            "so the broker never finishes a push after the client has reported a failure; the exceptions are a "
            "checkpoint mirror and a checkpoint delete, which the command stops waiting for after "
            "`CHECKPOINT_PUSH_TIMEOUT_SECONDS` and which the broker may still complete."
        ) in text

    def test_the_command_reference_describes_the_snapshot_on_claim_stop_and_block(self) -> None:
        flat = _one_line(_read(CLI_REFERENCE))
        link = f"[Checkpoint refs on origin]({CHECKPOINT_LINK})"

        assert (
            "Before the stash entries are written, `claim` takes one snapshot of the whole checkout to a "
            "`refs/devbench/checkpoint/<owner-id>` ref per displaced owner (all pointing at the same commit) and, when "
            "`git_ops.push_checkpoints` is on, mirrors those refs to `origin` through the push broker. A failed or "
            f"refused mirror is logged and never stops the claim, even when the broker cannot be reached. See {link}."
        ) in flat
        assert (
            "Before that it snapshots the unit's uncommitted work to its checkpoint ref, and as its last step it "
            f"mirrors that ref to `origin` (see {link}); a failed mirror is logged and never fails the stop."
        ) in flat
        assert (
            "Setting a unit to `blocked` first snapshots the target checkout (one checkpoint ref per unit that owns a "
            "displaced path, mirrored when `git_ops.push_checkpoints` is on) and then quarantines the residue, when "
            "the unit file names its checkout with a `Local path:` line and its repository with a `Repo:` line; a "
            "unit file without a `Local path:` line is not quarantined or checkpointed, and one without a `Repo:` "
            f"line is quarantined but not checkpointed. See {link}."
        ) in flat
        assert "`git_ops.push_checkpoints` has no environment override either." in flat

    def test_the_slack_page_names_the_three_events_and_the_per_kind_window(self) -> None:
        section = _one_line(_section(_read(SLACK_PAGE), "## Durability warnings"))

        assert "Three events send one: a failed branch push after a deferred commit (`branch-push-failed`;" in section
        assert "a checkpoint mirror that failed (`checkpoint-mirror-failed`)" in section
        assert (
            "a checkpoint mirror that the secret scan refused or could not scan (`checkpoint-mirror-refused`; see "
            f"[Checkpoint refs on origin]({CHECKPOINT_LINK}))."
        ) in section
        assert "(for a mirror, the unit ids separated by commas)" in section
        assert (
            "The reason is the text of git or of devbench, cut at 500 characters, and it can name a path on the "
            "machine that sent the warning."
        ) in section
        assert section.startswith("A durability warning tells you")
        assert "A durability warning is not one of the events above. It has no toggle under" in section
        assert (
            "The window is per event kind, so a failed and a refused mirror warn separately, and neither uses up the "
            "window of a branch-push warning."
        ) in section
        assert (
            "The log line of a failed or refused mirror is not throttled either, nor are the pending comments of a "
            "refused one."
        ) in section
        assert (
            "never changes the exit code of the command that tried to send (`git-ops`, `claim`, `set-status`, "
            "`log-tdd`, the stop handler of `devbench start` or its quota wait)."
        ) in section
        assert "http" not in section

    def test_the_yaml_reference_has_the_block_line_the_paragraph_after_the_other_one_and_the_sender_sentence(
        self,
    ) -> None:
        text = _read(YAML_REFERENCE)
        section = _section(text, "## `git_ops:` -- git workflow settings")
        block_lines = section.splitlines()
        after_commit = next(i for i, line in enumerate(block_lines) if line.startswith("  push_after_commit: true"))
        paragraphs = section.split("\n\n")
        first = next(i for i, p in enumerate(paragraphs) if p.startswith("`push_after_commit` has no environment"))

        assert block_lines[after_commit + 1] == (
            "  push_checkpoints: true        # mirror refs/devbench/checkpoint/<unit-id> snapshots to origin; "
            "false keeps them local; false under local_only"
        )
        assert paragraphs[first + 1] == (
            "`push_checkpoints` has no environment override and no per-repo override. A snapshot holds the whole "
            "working tree, including untracked files `.gitignore` does not exclude, so on a public repository anyone "
            "can read it; set it to `false` where in-progress work must not be exposed. See "
            f"[Checkpoint refs on origin]({CHECKPOINT_LINK})."
        )
        notifications = _one_line(_section(text, "## `notifications:` -- operator-facing Slack / webhook pings"))
        assert (
            "it is sent when `enabled` is true and a Slack webhook is set. The checkpoint-mirror warnings are not "
            "events either and are sent under the same conditions. See "
            "[Durability warnings](slack-notifications.md#durability-warnings)."
        ) in notifications

    def test_the_schema_description_and_the_config_docstring_are_the_ruled_text(self) -> None:
        schema = json.loads(_read("src/devbench/config-schema.json"))
        docstring = inspect.getdoc(GitOpsConfig) or ""

        assert (
            schema["properties"]["git_ops"]["properties"]["push_checkpoints"]["description"]
            == PUSH_CHECKPOINTS_SCHEMA_DESCRIPTION
        )
        assert docstring.index("push_after_commit:") < docstring.index("push_checkpoints:")
        assert docstring.index("defer_pr:") < docstring.index("push_after_commit:")

    def test_the_sample_config_carries_the_key_with_its_comment_after_the_other_key_and_still_loads(self) -> None:
        path = REPO_ROOT / "sample-config.yaml"
        lines = path.read_text(encoding="utf-8").splitlines()
        at = lines.index("  push_after_commit: true")

        assert lines[at + 1] == (
            "  # Mirror refs/devbench/checkpoint/<unit-id> snapshots of in-progress work to origin. A snapshot holds "
            "the whole working tree, including untracked files .gitignore does not exclude, so on a public repo anyone "
            "can read it; false keeps them local. Resolves to false under local_only; true with local_only is a load "
            "error. No environment override."
        )
        assert lines[at + 2] == "  push_checkpoints: true"
        assert load_runtime_config(path, {}).git_ops.push_checkpoints is True

    def test_the_configure_skill_asks_for_the_key_rejects_it_with_local_only_and_lists_it_in_the_summary(self) -> None:
        raw = _read(CONFIGURE_SKILL)
        step = _section(raw, "## Step 7 -- git_ops section")
        flat = _one_line(step)

        assert (
            "push_checkpoints -- When true, snapshots of in-progress work (refs/devbench/checkpoint/<unit-id>) are "
            "mirrored to origin."
        ) in flat
        assert (
            ">                         Checkpoint snapshots hold the whole working tree, including untracked files "
            ".gitignore does not exclude; on a public repo anyone can read them. Answer false if in-progress work "
            "must not be exposed."
        ) in step.splitlines()
        assert "Resolves to false under local_only. [true/false, default: true]" in flat
        reject = (
            "`push_checkpoints: true` (written explicitly) is incompatible with `local_only: true`. Reject with: "
            '> "[INVALID] push_checkpoints: true is incompatible with local_only: true. Re-enter."'
        )
        assert reject in flat
        assert flat.index("`push_after_commit: true` (written explicitly)") < flat.index(reject)
        assert (
            "git_ops: single_branch=<value>, defer_pr=<value>, push_after_commit=<value>, auto_finalize=<value>, "
            "auto_merge=<value>, push_checkpoints=<value>"
        ) in _one_line(raw)

    def test_the_skill_page_lists_the_key_and_the_row_that_keeps_checkpoints_local(self) -> None:
        text = _read(SKILL_PAGE)
        flat = _one_line(text)
        rows = text.splitlines()

        assert "`ci_failure_retry`, `local_only`, `push_checkpoints`." in flat
        row = rows.index("| Keep checkpoints local | `git_ops.push_checkpoints: false` |")
        assert rows[row - 1] == "| Keep the branch local until finalize | `git_ops.push_after_commit: false` |"


LIFECYCLE_HEADING = "### Checkpoint ref lifecycle"
LIFECYCLE_ANCHOR = _github_anchor(LIFECYCLE_HEADING)
LIFECYCLE_SEE = f"See [Checkpoint ref lifecycle]({GIT_OPS_MODES.removeprefix('docs/')}#{LIFECYCLE_ANCHOR})."
LIFECYCLE_COMMANDS = ("mark-done", "decline", "check-merge", "remove", "set-status")


def _own_section(text: str, heading: str) -> str:
    """The text under *heading* up to the next heading of the same or a higher level.

    ``_section`` of the secret-scan tests stops only at a heading of the same level, so a ``###`` section it reads
    runs on through the ``##`` heading that follows. The lifecycle subsection is the last one before one. A line inside
    a fenced block is never a heading: a shell comment starts with ``#`` too.
    """
    level = len(heading) - len(heading.lstrip("#"))
    lines = text.splitlines()
    start = lines.index(heading)
    fenced = False
    for index in range(start + 1, len(lines)):
        if lines[index].lstrip().startswith("```"):
            fenced = not fenced
        match = None if fenced else re.match(r"(#+) ", lines[index])
        if match and len(match.group(1)) <= level:
            return "\n".join(lines[start + 1 : index])
    return "\n".join(lines[start + 1 :])


@pytest.mark.unit
class TestCheckpointRefLifecycleDocs:
    """The remote delete of a checkpoint ref is described once, in ``docs/git-ops-modes.md``, and linked elsewhere."""

    @staticmethod
    def _lifecycle() -> str:
        return _own_section(_read(GIT_OPS_MODES), LIFECYCLE_HEADING)

    def test_the_anchor_is_the_slug_of_the_heading(self) -> None:
        assert LIFECYCLE_ANCHOR == "checkpoint-ref-lifecycle"

    def test_the_heading_is_the_last_subsection_of_the_checkpoint_section_before_the_decision_tree(self) -> None:
        text = _read(GIT_OPS_MODES)
        headings = [line for line in text.splitlines() if line.startswith("#") and not line.startswith("#!")]
        at = headings.index(LIFECYCLE_HEADING)

        assert headings.count(LIFECYCLE_HEADING) == 1
        assert headings[at - 1] == "### Recovering work in a fresh clone"
        assert headings[at : at + 4] == [
            LIFECYCLE_HEADING,
            "#### When a delete fails",
            "#### Manual cleanup",
            "## Decision tree",
        ]
        assert LIFECYCLE_HEADING in _section(text, CHECKPOINT_SECTION).splitlines()

    def test_the_table_has_the_five_stages_in_order(self) -> None:
        rows = [line for line in self._lifecycle().splitlines() if line.startswith("| ")]

        assert rows[0] == "| Stage | What happens |"
        assert [row.split(" | ")[0].removeprefix("| ") for row in rows[1:]] == [
            "Written",
            "Mirrored",
            "Deleted",
            "Kept",
            "Local ref",
        ]

    def test_the_table_says_what_deletes_what_keeps_and_that_the_local_ref_stays(self) -> None:
        flat = _one_line(self._lifecycle())

        assert (
            "| Deleted | With the key on, when a Task that has a local checkpoint ref becomes `done` or `declined`, "
            "or is removed with `devbench remove`, the ref is deleted from `origin`. |"
        ) in flat
        assert (
            "| Kept | The ref stays on `origin` when the delete fails, when the key is off at that moment, or when the "
            "unit has no local checkpoint ref. |"
        ) in flat
        assert (
            "| Local ref | devbench never deletes the local ref. It stays in the clone after the ref on `origin` is "
            "gone. |"
        ) in flat

    def test_the_rules_of_the_delete_are_stated(self) -> None:
        flat = _one_line(self._lifecycle())

        for needle in (
            "The delete is one `git push origin --delete refs/devbench/checkpoint/<unit id>` made through the push "
            "broker, so the token stays with the broker like every other push.",
            "It uploads nothing, so no secret scan runs, and it removes only that ref: no branch and no other ref is "
            "touched.",
            "It runs once the change is written and, for a command that appends a comment, once the comment is "
            "appended, never while the backlog lock is held, and it gives up after 20 seconds.",
            "A ref that is already absent counts as deleted.",
        ):
            assert needle in flat, needle

    def test_the_commands_and_the_two_limits_of_the_rule_are_stated(self) -> None:
        flat = _one_line(self._lifecycle())

        for needle in (
            "These commands delete the ref of a Task that has a local checkpoint ref: `mark-done`, `check-merge` (when "
            "it finds the pull request merged), `decline`, `set-status` to `done` or `declined` (one unit, or the "
            "bulk form with `--include` and `--exclude`), and `remove`.",
            "`remove` deletes the ref whatever the unit's status, so removing an in-progress Task leaves the local "
            "ref as the only copy of its saved work.",
            "A bulk `set-status` deletes after the whole batch is written, one unit after the other.",
            "Moving a unit to any other status never deletes its ref, and none of these commands deletes anything for "
            "a unit that is not a Task.",
        ):
            assert needle in flat, needle

    def test_a_failed_delete_never_stops_the_command_and_the_bulk_rules_are_stated(self) -> None:
        flat = _one_line(self._lifecycle())

        for needle in (
            "A delete that cannot finish (the broker is not running or refuses the request, `origin` is unreachable, "
            "the push is rejected, or the 20 seconds pass) never stops the command.",
            "The status change stays written, the command prints what it printed before and exits as before, and a "
            "warning is logged:",
            "`[CHECKPOINT_REMOTE_DELETE_FAILED] <unit id>: <reason>. Remove it with: git push origin --delete "
            "refs/devbench/checkpoint/<unit id>`.",
            "A success is logged as `[CHECKPOINT_REMOTE_DELETED] <unit id>`.",
            "Each unit of a bulk run gets its own delete and its own 20 seconds, so an unreachable `origin` can delay "
            "a bulk run by up to 20 seconds for every unit that has a local ref.",
            "If the bulk write itself fails partway, no delete runs, and the refs of the units already written stay "
            "until you remove them yourself.",
        ):
            assert needle in flat, needle

    def test_each_log_tag_is_written_once_on_the_page(self) -> None:
        text = _read(GIT_OPS_MODES)

        assert text.count("[CHECKPOINT_REMOTE_DELETED]") == 1
        assert text.count("[CHECKPOINT_REMOTE_DELETE_FAILED]") == 1

    def test_the_manual_cleanup_is_a_numbered_list_of_inline_commands(self) -> None:
        section = _own_section(_read(GIT_OPS_MODES), "#### Manual cleanup")
        numbered = [line for line in section.splitlines() if re.match(r"\d\. ", line)]
        flat = _one_line(section)

        assert [line[:3] for line in numbered] == ["1. ", "2. ", "3. "]
        assert "`git ls-remote origin 'refs/devbench/checkpoint/*'`" in numbered[0]
        assert "`git push origin --delete refs/devbench/checkpoint/<unit id>`" in numbered[1]
        assert "(turning the key off does not remove refs already on `origin`)" in flat
        assert "devbench's broker is not involved (see [Who can push](#who-can-push))" in flat
        assert "[Recovering work in a fresh clone](#recovering-work-in-a-fresh-clone)" in flat

    def test_the_subsection_adds_no_fence_no_broker_tag_and_no_uv_line(self) -> None:
        lifecycle = self._lifecycle()

        assert "```" not in lifecycle
        assert "[BROKER_UNAVAILABLE]" not in lifecycle
        assert "uv run" not in lifecycle
        assert chr(0x2014) not in lifecycle

    def test_the_links_of_the_subsection_resolve_to_headings_of_the_page(self) -> None:
        text = _read(GIT_OPS_MODES)
        anchors = {_github_anchor(line) for line in text.splitlines() if re.match(r"#{1,6} ", line)}
        links = re.findall(r"\]\(#([a-z0-9_-]+)\)", self._lifecycle())

        assert set(links) == {"who-can-push", "recovering-work-in-a-fresh-clone"}
        assert set(links) <= anchors

    def test_who_can_push_and_exposure_and_the_mirror_paragraph_and_the_deferred_paragraph_point_at_the_lifecycle(
        self,
    ) -> None:
        text = _read(GIT_OPS_MODES)
        link = f"[Checkpoint ref lifecycle](#{LIFECYCLE_ANCHOR})"

        assert "a mirror or a delete that fails logs a warning" in _one_line(_section(text, "### Who can push"))
        exposure = _one_line(_section(text, "### Exposure"))
        assert (
            f"Turning the key off does not remove refs that are already on `origin`. The manual cleanup is in {link}."
            in exposure
        )
        mirror = _one_line(_section(text, CHECKPOINT_SECTION))
        assert (
            "A failed delete of a finished unit's ref is also logged and never fails the command, but nothing retries "
            f"it by itself (see {link})."
        ) in mirror
        assert (
            "This is the second place where a command that cannot reach the broker does not exit 1; the first is "
            f"[Branch pushes in deferred mode](#{SUBSECTION_ANCHOR})."
        ) in mirror
        assert "(`[BROKER_REFUSED]`) is also a warning here, unlike the branch push, where it exits 1." in mirror
        assert f"{link})." in _one_line(_section(text, SUBSECTION))

    def test_the_guarded_methods_of_local_only_mode_name_the_delete(self) -> None:
        flat = _one_line(_section(_read(GIT_OPS_MODES), "## Local-only mode"))

        assert (
            "`commit_and_push`, `push_branch`, `create_tag`, `checkout_default_branch`, `delete_remote_checkpoint`, "
            "`rebase_and_force_push` and `mirror_checkpoints` are guarded"
        ) in flat

    @pytest.mark.parametrize("command", LIFECYCLE_COMMANDS)
    def test_each_command_section_of_the_reference_says_it_and_links_the_lifecycle(self, command: str) -> None:
        page = _read(CLI_REFERENCE)
        section = _one_line(_section(page, f"### `{command}`"))
        target = _read(GIT_OPS_MODES)
        anchors = {_github_anchor(line) for line in target.splitlines() if re.match(r"#{1,6} ", line)}

        assert "checkpoint ref on `origin`" in section
        assert LIFECYCLE_SEE in section
        assert LIFECYCLE_ANCHOR in anchors

    def test_the_remove_section_deletes_whatever_the_status_of_the_unit(self) -> None:
        section = _one_line(_section(_read(CLI_REFERENCE), "### `remove`"))

        assert (
            "It also deletes the unit's checkpoint ref on `origin`, whatever the unit's status, when the unit is a "
            "Task with a local checkpoint ref and `git_ops.push_checkpoints` is on; a failed delete logs a warning and "
            "does not change the output or the exit code."
        ) in section

    def test_the_other_sections_state_the_condition_and_that_a_failed_delete_changes_nothing(self) -> None:
        page = _read(CLI_REFERENCE)
        quiet = "a failed delete logs a warning and does not change the output or the exit code."

        mark_done = _one_line(_section(page, "### `mark-done`"))
        decline = _one_line(_section(page, "### `decline`"))
        check_merge = _one_line(_section(page, "### `check-merge`"))
        set_status = _one_line(_section(page, "### `set-status`"))
        assert (
            "When the unit is a Task with a local checkpoint ref and `git_ops.push_checkpoints` is on, it also deletes "
            f"the unit's checkpoint ref on `origin` once the unit is marked done; {quiet}"
        ) in mark_done
        assert (
            "When the unit is a Task with a local checkpoint ref and `git_ops.push_checkpoints` is on, it also deletes "
            f"the unit's checkpoint ref on `origin` once the unit is declined; {quiet}"
        ) in decline
        assert (
            "When it finds the pull request merged and moves the unit to done, it also deletes the unit's checkpoint "
            "ref on `origin`, as `mark-done` does."
        ) in check_merge
        assert (
            "Setting a Task to `done` or `declined`, one unit or many with `--include` and `--exclude`, also deletes "
            "each written unit's checkpoint ref on `origin` once the status is written and the backlog lock is "
            "released, when the unit has a local checkpoint ref and `git_ops.push_checkpoints` is on; any other status "
            "leaves the ref alone, and "
            f"{quiet}"
        ) in set_status

    def test_the_new_set_status_paragraph_sits_between_the_blocked_paragraph_and_the_promote_note(self) -> None:
        lines = _section(_read(CLI_REFERENCE), "### `set-status`").splitlines()
        blocked = next(
            i for i, line in enumerate(lines) if line.startswith("Setting a unit to `blocked` first snapshots")
        )
        note = next(i for i, line in enumerate(lines) if line.startswith("Note: to transition `draft -> in-queue`"))
        mine = next(i for i, line in enumerate(lines) if line.startswith("Setting a Task to `done` or `declined`"))

        assert blocked < mine < note
        assert lines[blocked + 1] == "" == lines[mine - 1]
        assert lines[mine + 1] == "" == lines[note - 1]


QUOTA_HANDLING = "docs/quota-handling.md"
MULTI_SESSION_RUNS = "docs/multi-session-runs.md"
QUOTA_ADR = "docs/adr/24-quota-wait-and-resume.md"
QUOTA_ADR_BASE_REFINEMENTS = 2
CLI_SOURCE = "src/devbench/cli.py"


def _anchors_of(page: str) -> list[str]:
    """The GitHub anchor of every heading of *page*, in order; the lines inside fenced blocks are not headings."""
    anchors = []
    fenced = False
    for line in page.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced and re.match(r"#{1,6} ", line):
            anchors.append(_github_anchor(line))
    return anchors


def _links_to(text: str, page: str) -> list[str]:
    """The anchors of the links in *text* whose target is *page* (``page#anchor`` or ``../page#anchor``)."""
    return re.findall(rf"\]\((?:\.\./)?{re.escape(page)}#([a-z0-9_-]+)\)", text)


def _methods_of(relative: str, class_name: str) -> set[str]:
    """The test functions defined in the body of *class_name* in a test file, read as text."""
    body = re.search(rf"^class {class_name}\b.*?(?=^class |\Z)", _read(relative), flags=re.DOTALL | re.MULTILINE)
    assert body, f"{relative} has no class {class_name}"
    return set(re.findall(r"^    def (test_\w+)\(", body.group(0), flags=re.MULTILINE))


@pytest.mark.unit
class TestStopStatementsAreCurrent:
    """A stop returns the in-flight unit to ``in-queue``: no page, comment or docstring says it forces ``blocked``."""

    def test_the_quota_page_says_a_stop_returns_the_unit_to_the_queue(self) -> None:
        page = _read(QUOTA_HANDLING)
        flat = _one_line(page)
        no_shield = _one_line(_section(page, "## No shield"))
        interrupting = _one_line(_own_section(page, "### Interrupting a paused orchestrator safely (journey J-2)"))
        inspecting = _one_line(_own_section(page, "### Inspecting an in-progress pause (journey J-3)"))

        for stale in ("force-transitions the in-flight work unit to", "force-transitioned to", "force-blocks"):
            assert stale not in flat, stale
        assert re.search(r"is left\W+blocked", flat) is None
        assert "returns the in-flight work unit to `in-queue`" in no_shield
        assert "in-queue" in interrupting
        assert "devbench set-status" not in interrupting
        assert (
            "(while the wait lasts, only a stop returns it to `in-queue`; `restart_wu` acts after the wait)"
            in inspecting
        )

    def test_step_7_of_the_multi_session_page_says_the_unit_returns_to_the_queue(self) -> None:
        section = _one_line(_own_section(_read(MULTI_SESSION_RUNS), "### Step 7 -- Stop a session immediately"))

        assert "blocked" not in section
        assert "sync-blocked" not in section
        assert "returns the in-flight work unit to `in-queue`" in section
        assert "restores the work it displaced, or fails with the entry intact when the restore is declined" in section
        assert "whatever work was displaced" not in section
        assert _links_to(section, "cli-reference.md") == ["stop"]
        assert _anchors_of(_read(CLI_REFERENCE)).count("stop") == 1

    def test_the_stop_section_of_the_reference_says_the_unit_returns_to_the_queue(self) -> None:
        section = _own_section(_read(CLI_REFERENCE), "### `stop`")
        flat = _one_line(section)
        first = _one_line(next(block for block in section.split("\n\n") if block.strip() and "```" not in block))
        example = flat.partition("**Worked example:**")[2]

        for stale in ("is marked `blocked`", "block its in-flight work unit", "blocks its WU"):
            assert stale not in flat, stale
        assert "in-queue" in first
        assert "in-queue" in example

    def test_the_docstrings_and_the_comment_of_the_source_say_the_unit_returns_to_the_queue(self) -> None:
        from devbench import cli

        stop = _one_line(inspect.getdoc(cli.cmd_stop) or "")
        instance = _one_line(inspect.getdoc(cli.cmd_stop_instance) or "")
        # A comment block is flattened with its ``#:`` markers, so a phrase that wraps inside one is found too.
        source = re.sub(r"\s+(?:#:?\s+)?", " ", _read(CLI_SOURCE))

        assert "in-queue" in stop
        assert "blocked" not in stop
        assert re.search(r"forces (any|the) in-flight work unit to", source) is None
        assert "in-queue" in instance
        assert "[CHECKPOINT_SKIPPED]" in instance
        assert "in-flight work is lost" not in instance

    def test_the_adr_gains_one_dated_refinement_and_keeps_its_history(self) -> None:
        text = _read(QUOTA_ADR)
        blocks = text.split("\n\n")
        refinements = [at for at, block in enumerate(blocks) if block.startswith("**Refinement (")]
        newest = _one_line(blocks[refinements[-1]])

        assert len(refinements) == QUOTA_ADR_BASE_REFINEMENTS + 1
        assert refinements[-1] + 1 == blocks.index("## Context")
        assert re.match(r"\*\*Refinement \(\d{4}-\d{2}-\d{2}, stop and work checkpoint\):\*\*", newest)
        assert "`in-queue`" in newest
        assert "(../cli-reference.md#stop)" in newest
        assert "(../quota-handling.md#work-checkpoint-at-the-start-of-a-wait)" in newest
        flat = _one_line(text)
        assert "force-block the in-flight work unit" in flat
        assert "force-transitioned to" in flat

    def test_the_tests_that_said_blocked_are_renamed_and_their_class_says_the_unit_is_requeued(self) -> None:
        cli_tests = _methods_of("tests/test_cli.py", "TestCmdStartSigtermHandler")
        session_tests = _methods_of("tests/test_docs/test_cli_reference_sessions.py", "TestStopSessionFlag")

        assert "test_interrupted_on_stop_audit_constant_defined" in cli_tests
        assert "test_forced_blocked_on_stop_audit_constant_defined" not in cli_tests
        assert "SIGTERM handler in cmd_start returns the in-flight WU to the queue." in _read("tests/test_cli.py")
        assert "test_stop_returns_in_flight_wu_to_the_queue_documented" in session_tests
        assert "test_stop_blocks_in_flight_wu_documented" not in session_tests


QUOTA_SECTION = "## Work checkpoint at the start of a wait"
TRIGGERS_LEAD = "**At each TDD phase and quota wait.**"
TAKEN_LEAD = "**When a snapshot is taken.**"
SKIPPED_LEAD = "**When a snapshot is skipped.**"
SKIPPED_OLD_CLAUSE = "the stop, the claim or the block goes on"
SKIPPED_NEW_CLAUSE = "the stop, the claim, the block, the `log-tdd` entry or the quota wait goes on"
SKIPPED_PARAGRAPH_BEFORE = (
    "**When a snapshot is skipped.** A repository with no commit yet, no git identity, a git failure, or a git command "
    "that runs longer than 60 seconds gives `[CHECKPOINT_SKIPPED]`, and the stop, the claim or the block goes on. A "
    "very large untracked tree can reach that limit, and files that a git filter rewrites (for example Git LFS) are "
    "not guaranteed to restore as they were."
)
README_ROW = "| **Upgrading to 0.7.0** | [docs/migration-0.7.0.md](docs/migration-0.7.0.md) |"
HARD_CRASH_SENTENCE = (
    "After a hard crash (a SIGKILL, for example) the ref of the newest snapshot that succeeded still holds the work as "
    "of that moment; anything written after it is not in a ref."
)
NEW_TEXT_FORBIDDEN = ("0.6.0", "only method that asks for an upload", "[BROKER_UNAVAILABLE]", "uv run")


def _paragraphs_of(section: str) -> list[str]:
    """The paragraphs of *section* in order, each flattened to one line."""
    return [_one_line(block) for block in section.split("\n\n") if block.strip()]


def _the_only_link_to(text: str, page: str) -> str:
    """The anchor of the one link in *text* that targets *page*."""
    anchors = _links_to(text, page)
    assert len(anchors) == 1, anchors
    return anchors[0]


@pytest.mark.unit
class TestCheckpointTriggersDocumented:
    """The pages name the two new checkpoint moments, each fact once, and every link to them resolves."""

    @staticmethod
    def _paragraphs() -> list[str]:
        return _paragraphs_of(_section(_read(GIT_OPS_MODES), CHECKPOINT_SECTION))

    def test_layer_one_of_the_isolation_section_lists_the_two_moments(self) -> None:
        layer = _one_line(_section(_read(GIT_OPS_MODES), "## Checkout isolation and interrupted work"))

        assert (
            "at the stop handler, before any quarantine, after each `log-tdd` phase entry and when a quota wait begins"
        ) in layer

    def test_the_taken_paragraph_says_when_and_what_a_crash_leaves(self) -> None:
        taken = next(p for p in self._paragraphs() if p.startswith(TAKEN_LEAD))

        assert "after each `log-tdd` entry for the phases `RED`, `GREEN` and `REFACTOR`" in taken
        assert (
            "and when a quota wait begins (see **At each TDD phase and quota wait** below); no timer takes one."
            in taken
        )
        assert taken.endswith(HARD_CRASH_SENTENCE)
        assert "A hard crash (SIGKILL, power loss) loses only the uncommitted work" not in _one_line(
            _read(GIT_OPS_MODES)
        )

    def test_the_new_paragraph_is_unique_sits_between_its_neighbours_and_says_what_it_must(self) -> None:
        paragraphs = self._paragraphs()
        leads = [p for p in paragraphs if p.startswith(TRIGGERS_LEAD)]
        at = paragraphs.index(leads[0])

        assert len(leads) == 1
        assert paragraphs[at - 1].startswith(TAKEN_LEAD)
        assert paragraphs[at + 1].startswith("**What a snapshot holds.**")
        for needle in (
            "`RED_OBSERVED`",
            "`GREEN_GREEN_OBSERVED`",
            "`[CHECKPOINT_SKIPPED]`",
            "`[CHECKPOINT_MIRROR_FAILED]`",
            "`[CHECKPOINT_MIRROR_REFUSED]`",
            "first in-progress unit",
            "no new findings file",
            "no new `[SECRET_SCAN_PENDING]` comment",
            "`on_exhaustion: fail`",
            "(`on_exhaustion: fail` or `on_exhaustion: drain`) takes none, "
            "and a wait that times out takes no second one",
            "so every phase entry that finds changed work adds objects to the clone",
            "A tree that still has changes is snapshotted and mirrored at every entry, "
            "even if nothing changed since the last one, and devbench does not skip, throttle or cap them",
            "Only the unit's newest findings file is compared, so findings that change at every entry "
            "(two secrets that alternate, or a line that moves) write a new file and a new comment each time",
        ):
            assert needle in leads[0], needle
        assert "or a timeout) takes none" not in leads[0]
        assert _the_only_link_to(leads[0], "quota-handling.md") == _github_anchor(QUOTA_SECTION)
        assert _anchors_of(_read(QUOTA_HANDLING)).count(_github_anchor(QUOTA_SECTION)) == 1
        assert not any(word in leads[0] for word in NEW_TEXT_FORBIDDEN)

    def test_the_section_gains_no_heading_and_the_skipped_paragraph_gains_one_clause(self) -> None:
        text = _read(GIT_OPS_MODES)
        section = _section(text, CHECKPOINT_SECTION)
        subheadings = [line for line in section.splitlines() if line.startswith("### ")]
        skipped = next(p for p in self._paragraphs() if p.startswith(SKIPPED_LEAD))

        assert subheadings == ["### Exposure", "### Recovering work in a fresh clone", "### Checkpoint ref lifecycle"]
        assert SKIPPED_NEW_CLAUSE in skipped
        assert SKIPPED_OLD_CLAUSE not in _one_line(text)
        assert skipped.replace(SKIPPED_NEW_CLAUSE, SKIPPED_OLD_CLAUSE) == SKIPPED_PARAGRAPH_BEFORE

    def test_who_can_push_extends_the_exception_to_log_tdd_and_the_quota_wait(self) -> None:
        section = _one_line(_own_section(_read(GIT_OPS_MODES), "### Who can push"))

        assert "a mirror or a delete that fails logs a warning" in section
        assert (
            "The same holds for `devbench log-tdd` and for the start of a quota wait: a checkpoint or mirror that "
            "fails there is a warning in the log and never changes what the command prints, its exit code or the wait."
        ) in section

    def test_the_fact_that_a_repeated_refusal_writes_no_new_findings_file_has_one_home(self) -> None:
        pages = [*sorted((REPO_ROOT / "docs").rglob("*.md")), REPO_ROOT / "README.md"]
        holders = [
            path.relative_to(REPO_ROOT).as_posix()
            for path in pages
            if "no new findings file" in _one_line(path.read_text(encoding="utf-8"))
        ]

        assert holders == [GIT_OPS_MODES]

    def test_the_log_tdd_section_of_the_reference_describes_the_checkpoint(self) -> None:
        section = _one_line(_own_section(_read(CLI_REFERENCE), "### `log-tdd`"))
        remove = _one_line(_own_section(_read(CLI_REFERENCE), "### `remove`"))

        for needle in (
            "prints one JSON line",
            "`refs/devbench/checkpoint/<unit-id>`",
            "whatever `push_checkpoints` says",
            "never take one",
            "The output and the exit code are those of a run without the checkpoint",
        ):
            assert needle in section, needle
        assert _the_only_link_to(section, "git-ops-modes.md") == CHECKPOINT_ANCHOR
        assert _anchors_of(_read(GIT_OPS_MODES)).count(CHECKPOINT_ANCHOR) == 1
        assert "checkpoint ref on `origin`" in remove
        assert "whatever the unit's status" in remove

    def test_the_quota_page_has_the_section_in_place_and_its_five_bullets(self) -> None:
        page = _read(QUOTA_HANDLING)
        headings = [line for line in page.splitlines() if line.startswith("## ")]
        section = _one_line(_section(page, QUOTA_SECTION))
        chunks = re.split(r"\n(?=- )", _section(page, QUOTA_SECTION))
        bullets = [chunk for chunk in chunks if chunk.startswith("- ")]

        assert headings.count(QUOTA_SECTION) == 1
        assert headings.index("## No shield") + 1 == headings.index(QUOTA_SECTION) == headings.index("## Markers") - 1
        assert len(bullets) == 5
        for needle in (
            "status is not changed",
            "first one in backlog order",
            "`[CHECKPOINT_SKIPPED]`",
            "`audit_comment_on_wait`",
            "`on_exhaustion: fail`",
            "so that work is in a checkpoint ref before a wait that can last hours starts "
            "(a skipped snapshot, and untracked files that `.gitignore` excludes, are not saved)",
        ):
            assert needle in section, needle
        assert "loses only" not in section
        assert (
            "takes no snapshot of its own, and a wait that times out takes no second one, so the snapshot from the "
            "start of that wait is the last one that wait took."
        ) in _one_line(bullets[-1])
        assert _the_only_link_to(section, "git-ops-modes.md") == CHECKPOINT_ANCHOR
        assert not any(word in section for word in NEW_TEXT_FORBIDDEN)

    def test_the_lifecycle_and_the_marker_row_say_which_checkpoint_is_which(self) -> None:
        page = _read(QUOTA_HANDLING)
        lifecycle = _one_line(_section(page, "## Pause lifecycle"))
        row = next(line for line in page.splitlines() if line.startswith("| `[QUOTA_WAITING]` |"))

        assert "This is the quota pause record; it is unrelated to the unit's work checkpoint of step 3." in lifecycle
        assert (
            'then the in-flight unit\'s work is checkpointed (see "Work checkpoint at the start of a wait" below)'
        ) in lifecycle
        assert "The pause begins, immediately after the quota pause record is written." in row
        assert "immediately after the checkpoint is written" not in row

    def test_the_architecture_row_names_every_caller_by_link(self) -> None:
        row = next(line for line in _read(ARCHITECTURE).splitlines() if line.startswith("| `mirror_checkpoints("))

        assert "called wherever devbench writes a checkpoint" in row
        assert _the_only_link_to(row, "git-ops-modes.md") == CHECKPOINT_ANCHOR
        assert "called by the stop, claim and block paths" not in row

    def test_the_slack_page_lists_log_tdd_and_the_quota_wait_once(self) -> None:
        section = _one_line(_section(_read(SLACK_PAGE), "## Durability warnings"))

        assert (
            "never changes the exit code of the command that tried to send (`git-ops`, `claim`, `set-status`, "
            "`log-tdd`, the stop handler of `devbench start` or its quota wait)."
        ) in section
        assert "`set-status` or the stop handler of `devbench start`)." not in section
        assert section.count("never changes the exit code of the command that tried to send") == 1

    def test_the_readme_row_is_the_last_of_the_table_and_the_only_line_naming_the_page(self) -> None:
        lines = _read("README.md").splitlines()
        table = lines[lines.index("### Where to go next") :]
        rows = [line for line in table[: table.index("## Table of contents")] if line.startswith("| ")]

        assert [line for line in lines if "docs/migration-0.7.0.md" in line] == [README_ROW]
        assert rows[-1] == README_ROW
        assert len([row for row in rows if "docs/releasing.md" in row]) == 1
        assert len([row for row in rows if "docs/secret-scanning.md" in row]) == 1

    @pytest.mark.parametrize("page", [GIT_OPS_MODES, CLI_REFERENCE, QUOTA_HANDLING, ARCHITECTURE, "README.md"])
    def test_no_page_of_the_unit_holds_an_em_dash(self, page: str) -> None:
        assert chr(0x2014) not in _read(page)

    def test_the_slack_section_the_unit_edits_holds_no_em_dash(self) -> None:
        """The page holds older em dashes elsewhere; the unit edits only the durability warnings section."""
        assert chr(0x2014) not in _section(_read(SLACK_PAGE), "## Durability warnings")


MIGRATION_PAGE = "docs/migration-0.7.0.md"
MIGRATION_TITLE = "# Migration: devbench 0.6.x -> 0.7.0"
MIGRATION_GROUPS = (
    ("## Before you upgrade", (1, 2, 3)),
    ("## What changes without any setting", (4, 5, 6, 7, 8, 9, 10, 11, 12, 13)),
    ("## New and optional", (14,)),
)
# One row per numbered item: its number, its exact title, the words its text must hold and the links it holds, in order.
MIGRATION_ROWS = (
    (
        1,
        "gitleaks and git 2.44",
        (
            "make print-gitleaks-version",
            "make install-gitleaks",
            "`git_ops.local_only` set to `true` nothing is pushed",
            "devbench check",
            "devbench start",
        ),
        (
            "zero-to-ready.md#install-gitleaks",
            "git-ops-modes.md#requirements-and-preflight",
            "secret-scanning.md#the-runtime-layer",
        ),
    ),
    (
        2,
        "Linux sandbox requirements",
        ("bubblewrap", "socat", "Node.js", "srt", "after a reboot"),
        ("zero-to-ready.md#agent-sandbox-on-linux",),
    ),
    (
        3,
        "A GitHub token to start",
        ("devbench start", "GH_TOKEN", "keyring", "`git_ops.local_only` set to `true` no broker starts"),
        ("cli-reference.md#github-token",),
    ),
    (
        4,
        "The branch is pushed after every commit",
        (
            "defer_pr",
            "git_ops.push_after_commit",
            "git_ops.push_checkpoints",
            "git-ops-finalize",
            "for one of the reasons the first section linked below lists "
            "(an unreachable or rejecting `origin`, a missing token, a timeout) "
            "is logged and reported but never blocks the unit",
            "a secret found by the push is item 5",
        ),
        (
            "git-ops-modes.md#branch-pushes-in-deferred-mode",
            "devbench-yaml-reference.md#default-semantics-for-new-and-changed-keys",
        ),
    ),
    (
        5,
        "Pushes and commits can be refused for a secret",
        (
            "`git-ops`",
            "exits `4`",
            "three attempts",
            "no setting",
            "When the scan of staged files or of the commits about to be pushed finds a secret, `git-ops` exits `4`",
            "turns the scan off for a push",
        ),
        ("git-ops-modes.md#secret-scan-before-every-push", "git-ops-modes.md#when-a-secret-is-found"),
    ),
    (
        6,
        "In-progress work is mirrored to origin",
        ("git_ops.push_checkpoints", "git_ops.local_only", "public repository", "earlier release"),
        ("git-ops-modes.md#checkpoint-refs-on-origin", "git-ops-modes.md#exposure"),
    ),
    (
        7,
        "More checkpoints",
        (
            "log-tdd",
            "quota wait",
            "git_ops.push_checkpoints",
            "for an in-progress unit with changed work, after each `log-tdd` entry",
        ),
        (
            "git-ops-modes.md#checkpoint-refs-on-origin",
            "cli-reference.md#log-tdd",
            "quota-handling.md#work-checkpoint-at-the-start-of-a-wait",
        ),
    ),
    (
        8,
        "Finished and removed units delete their checkpoint ref",
        ("devbench remove", "whatever the unit's status", "done", "declined", "Task that has a local checkpoint ref"),
        ("git-ops-modes.md#checkpoint-ref-lifecycle",),
    ),
    (
        9,
        "Agents never push",
        (
            "devbench merge-batch-pr",
            "devbench pr-reply",
            "Under `devbench start`, agent sessions hold no GitHub credential",
            "the limits that remain are listed under Who can push",
        ),
        (
            "git-ops-modes.md#agents-never-push",
            "cli-reference.md#merge-batch-pr",
            "cli-reference.md#pr-reply",
        ),
    ),
    (
        10,
        "The agent sandbox",
        ("agent_sandbox.allow_write", "Under `devbench start`, agent sessions run in an operating-system sandbox"),
        ("devbench-yaml-reference.md#agent_sandbox----extra-writable-paths-for-agent-sessions",),
    ),
    (
        11,
        "The credential sweep",
        (
            "VS Code Dev Containers",
            "`git_ops.local_only` set to `true` the sweep does not run",
            "checks the places that Who can push lists for a GitHub credential an agent could read",
        ),
        ("git-ops-modes.md#who-can-push",),
    ),
    (
        12,
        "Sockets on Linux",
        (
            "SSH_AUTH_SOCK",
            "canary",
            "cannot be carried out",
            "also under `git_ops.local_only`",
            "hides the sockets in the temp directories it gives empty views of "
            "and the sockets that three environment variables name",
            "proves with canary sockets before an agent runs that the private views hold "
            "and that the `SSH_AUTH_SOCK` socket cannot be reached, also under `git_ops.local_only`",
        ),
        ("git-ops-modes.md#who-can-push", "zero-to-ready.md#agent-sandbox-on-linux"),
    ),
    (
        13,
        "Docker through a proxy",
        ("agent_docker.allow_mounts", "agent_docker.daemon_socket"),
        (
            "devbench-yaml-reference.md#agent_docker----docker-for-agent-sessions",
            "zero-to-ready.md#docker-for-agents",
        ),
    ),
    (
        14,
        "Verification, off by default",
        (
            "off until you enable it",
            "no command runs and no file is written before then",
            "are listed at the top of its page",
        ),
        ("verification.md#migration",),
    ),
)
# What the page may not hold, each with the name the failing row shows: no tracker, ruling or unit id, no issue
# number, no bracketed log tag, no fenced block, no URL and no em dash.
MIGRATION_FORBIDDEN_PATTERNS = {
    "epic-and-feature-id": r"E\d+-F\d+",
    "requirement-or-ruling-id": r"\b(?:B|FR|AC|D|P|Q|R\d|A|F)-\d+\b",
    "numbered-ruling-id": r"\b[A-Z]{1,2}\d+-\d+\b",
    "unit-id": r"\bU\d+\b",
    "issue-number": r"#\d+",
    "bracketed-log-tag": r"\[[A-Z][A-Z_]{3,}\]",
    "fenced-block": r"^\s*(?:```|~~~)",
    "url": r"https?:",
    "em-dash": chr(0x2014),
}
# Text with a home elsewhere: the state directory and the token variable belong to the pages that describe them, the
# last release number of the old line would go stale, and the Node.js minimum lives on the linked sandbox page only.
MIGRATION_FORBIDDEN_TEXT = {
    "state-directory": "~/.local/state",
    "token-file-variable": "DEVBENCH_GH_TOKEN_FILE",
    "old-release-number": "0.6.0",
    "node-minimum": "20.11",
}
MIGRATION_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")


def _migration_items(text: str) -> list[tuple[int, str, str]]:
    """The numbered items of the page as (number, title, text), each text flattened to one line."""
    items: list[list[str]] = []
    current: list[str] | None = None
    for line in text.splitlines():
        if re.match(r"\d+\. \*\*", line):
            current = [line]
            items.append(current)
        elif current is not None and line.strip() and not line.startswith("#"):
            current.append(line)
        else:
            current = None
    parsed = []
    for lines in items:
        flat = _one_line(" ".join(lines))
        head = re.match(r"(\d+)\. \*\*(.+?)\.\*\*", flat)
        assert head, flat
        parsed.append((int(head.group(1)), head.group(2), flat))
    return parsed


def _code_spans(text: str) -> list[str]:
    return re.findall(r"`([^`]+)`", _one_line(text))


def _schema_has_path(dotted: str) -> bool:
    node = json.loads(_read("src/devbench/config-schema.json"))
    for key in dotted.split("."):
        node = node.get("properties", {}).get(key)
        if node is None:
            return False
    return True


@pytest.mark.unit
class TestMigrationDocument:
    """``docs/migration-0.7.0.md`` lists the fourteen upgrade topics, and every link of it lands on one heading."""

    @staticmethod
    def _page() -> str:
        return _read(MIGRATION_PAGE)

    def test_the_page_opens_with_its_title_and_has_its_three_groups_in_order(self) -> None:
        text = self._page()

        assert text.splitlines()[0] == MIGRATION_TITLE
        assert re.findall(r"^#{1,6} .+$", text, flags=re.MULTILINE) == [
            MIGRATION_TITLE,
            *[heading for heading, _ in MIGRATION_GROUPS],
        ]

    def test_the_introduction_says_an_existing_file_loads_unchanged_and_which_machines_upgrade_first(self) -> None:
        intro = _one_line(self._page().split("\n## ", 1)[0])

        assert "An existing `devbench.yaml` loads unchanged: nothing is removed or rejected." in intro
        assert (
            "Upgrade every machine that reads a `devbench.yaml` before you write a new key in it, because an older "
            "devbench rejects a key it does not know."
        ) in intro

    def test_the_items_are_numbered_one_to_fourteen_with_their_titles_each_once_in_its_group(self) -> None:
        text = self._page()
        items = _migration_items(text)

        assert [(number, title) for number, title, _ in items] == [(row[0], row[1]) for row in MIGRATION_ROWS]
        for _, title, _ in items:
            assert text.count(f"**{title}.**") == 1, title
        groups = re.split(r"^(?=## )", text, flags=re.MULTILINE)[1:]
        assert [[number for number, _, _ in _migration_items(group)] for group in groups] == [
            list(numbers) for _, numbers in MIGRATION_GROUPS
        ]

    @pytest.mark.parametrize(
        ("number", "title", "words", "links"),
        MIGRATION_ROWS,
        ids=[f"item-{row[0]}" for row in MIGRATION_ROWS],
    )
    def test_each_item_holds_its_words_and_links_its_owning_sections(
        self, number: int, title: str, words: tuple[str, ...], links: tuple[str, ...]
    ) -> None:
        text = next(flat for at, _, flat in _migration_items(self._page()) if at == number)

        for word in words:
            assert word in text, word
        assert [target for _, target in MIGRATION_LINK.findall(text)] == list(links)

    def test_every_link_of_the_page_names_a_page_beside_it_and_exactly_one_heading_of_that_page(self) -> None:
        links = [target for _, target in MIGRATION_LINK.findall(_one_line(self._page()))]

        assert sorted(set(links)) == sorted({target for row in MIGRATION_ROWS for target in row[3]})
        for target in links:
            page, _, anchor = target.partition("#")
            assert (REPO_ROOT / "docs" / page).is_file(), target
            assert anchor, target
            assert _anchors_of(_read(f"docs/{page}")).count(anchor) == 1, target

    @pytest.mark.parametrize("name", sorted(MIGRATION_FORBIDDEN_PATTERNS))
    def test_the_page_holds_no_id_no_issue_number_no_log_tag_no_fence_no_url_and_no_em_dash(self, name: str) -> None:
        assert re.search(MIGRATION_FORBIDDEN_PATTERNS[name], self._page(), flags=re.MULTILINE) is None

    @pytest.mark.parametrize("pin", ["GITLEAKS_VERSION", "SANDBOX_RUNTIME_VERSION"])
    def test_the_page_repeats_neither_pinned_version(self, pin: str) -> None:
        from devbench import constants

        assert getattr(constants, pin) not in self._page()

    @pytest.mark.parametrize("name", sorted(MIGRATION_FORBIDDEN_TEXT))
    def test_the_page_names_no_state_path_no_token_variable_and_no_number_that_has_a_home_elsewhere(
        self, name: str
    ) -> None:
        assert MIGRATION_FORBIDDEN_TEXT[name] not in self._page()

    def test_every_dotted_key_in_inline_code_is_a_path_of_the_schema(self) -> None:
        # A file name such as ``devbench.yaml`` has the same shape as a key, and ends in an extension.
        keys = {
            span
            for span in _code_spans(self._page())
            if re.fullmatch(r"[a-z_]+(?:\.[a-z_]+)+", span) and not span.endswith((".yaml", ".json", ".md"))
        }

        assert keys == {
            "git_ops.local_only",
            "git_ops.push_after_commit",
            "git_ops.push_checkpoints",
            "agent_sandbox.allow_write",
            "agent_docker.allow_mounts",
            "agent_docker.daemon_socket",
        }
        for key in keys:
            assert _schema_has_path(key), key

    def test_every_make_target_in_inline_code_is_a_target_of_the_makefile(self) -> None:
        targets = set(re.findall(r"^([A-Za-z][\w-]*)\s*:(?!=)", _read("Makefile"), flags=re.MULTILINE))
        named = {span.split()[1] for span in _code_spans(self._page()) if re.fullmatch(r"make \S+", span)}

        assert named == {"print-gitleaks-version", "install-gitleaks"}
        assert named <= targets

    def test_every_devbench_command_in_inline_code_is_a_command_of_the_cli(self) -> None:
        from devbench import cli

        named = {span.split()[1] for span in _code_spans(self._page()) if re.fullmatch(r"devbench [a-z][a-z-]*", span)}

        assert named == {"check", "start", "remove", "merge-batch-pr", "pr-reply"}
        assert named <= set(cli._COMMANDS)

    def test_the_readme_row_links_the_page_that_exists(self) -> None:
        row = next(line for line in _read("README.md").splitlines() if "docs/migration-0.7.0.md" in line)

        assert row == README_ROW
        assert (REPO_ROOT / MIGRATION_PAGE).is_file()

    def test_the_sockets_paragraph_of_the_push_page_names_both_refusals_item_twelve_relies_on(self) -> None:
        section = _own_section(_read(GIT_OPS_MODES), "### Who can push")
        paragraph = next(p for p in _paragraphs_of(section) if p.startswith("**Sockets on Linux.**"))

        assert "refuses to run when one connects" in paragraph
        assert "when the proof cannot run" in paragraph
