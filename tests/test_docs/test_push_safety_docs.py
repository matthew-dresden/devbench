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
from test_config_loader import DEFER_PR_SCHEMA_DESCRIPTION, PUSH_AFTER_COMMIT_SCHEMA_DESCRIPTION
from test_docs.test_secret_scan_docs import _github_anchor, _section

from devbench.config_loader import GitOpsConfig, load_runtime_config

REPO_ROOT = Path(__file__).resolve().parents[2]
SUBSECTION = "### Branch pushes in deferred mode"
SUBSECTION_ANCHOR = _github_anchor(SUBSECTION)
SUBSECTION_LINK = f"git-ops-modes.md#{SUBSECTION_ANCHOR}"
GIT_OPS_MODES = "docs/git-ops-modes.md"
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
        assert "This is the one place where a command that cannot reach the broker does not exit 1." in section
        assert "**Keeping the branch local.** Set `git_ops.push_after_commit: false`" in section
        assert "**Outside an agent session.**" in section
        assert "(see [Who can push](#who-can-push))" in section

    def test_the_defer_pr_section_and_the_at_a_glance_row_say_the_branch_is_pushed(self) -> None:
        text = _read(GIT_OPS_MODES)
        section = _one_line(_section(text, "## Single-branch + defer-PR mode"))

        assert "No (one batch PR; the branch is pushed after each commit)" in text
        assert ("Every work unit commits to the same branch via `commit_local()` and pushes it (no PR).") in section
        assert "it pushes anything the remote still lacks" in section

    def test_who_can_push_names_the_one_exception_to_the_broker_rule(self) -> None:
        section = _one_line(_section(_read(GIT_OPS_MODES), "### Who can push"))

        assert (
            "The one exception is the branch push after a deferred commit, which warns instead "
            f"(see [Branch pushes in deferred mode](#{SUBSECTION_ANCHOR}))."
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
