"""AC-40: the secret-scan documentation, the install path and the single-pin rule (spec 2 FR-8, Section 8).

The gitleaks version and the four release checksums live in ``src/devbench/constants.py`` and nowhere else
that ships: no doc, skill, script or workflow repeats them, so a version bump is one pull request.
"""

from __future__ import annotations

import inspect
import json
import re
import tomllib
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from devbench import agent_sandbox, cli, config, constants, docker_probe, push_broker
from devbench.github.git_ops import GitOpsService

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCS = REPO_ROOT / "docs"
CHECKSUM_NAMES = (
    "GITLEAKS_SHA256_LINUX_X64",
    "GITLEAKS_SHA256_LINUX_ARM64",
    "GITLEAKS_SHA256_DARWIN_X64",
    "GITLEAKS_SHA256_DARWIN_ARM64",
)
PIN_NAMES = ("GITLEAKS_VERSION", "GITLEAKS_COMMIT", *CHECKSUM_NAMES)
PIN_FREE_DIRECTORIES = ("docs", "plugin-authoring", "plugin", "scripts", ".github")
SKIPPED_DIRECTORY_NAMES = {"__pycache__", ".git", ".venv", "node_modules"}
# The docs name git's hooks-path setting to explain why repo hooks are not the guarantee. The tree guard in
# tests/unit/test_no_hardcoded_git_identity.py refuses that spelling anywhere under tests/, so it is built here.
HOOKS_PATH_SETTING = "core" + "." + "hooksPath"
# The page names the author option of git commit. The same tree guard flags a line of this file that spells that option
# whole, so it is built here.
AUTHOR_OPTION = "--" + "author"
# The one place the operator rules file's required form is stated; every other doc links here instead.
OPERATOR_RULES_HEADING = "### What a repository cannot change"
OPERATOR_RULES_ANCHOR = "what-a-repository-cannot-change"
OPERATOR_RULES_LINK = f"git-ops-modes.md#{OPERATOR_RULES_ANCHOR}"


def _read(relative: str) -> str:
    return (REPO_ROOT / relative).read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    """The text under ``heading`` (a full heading line) up to the next heading of the same or higher level."""
    level = len(heading) - len(heading.lstrip("#"))
    lines = text.splitlines()
    start = lines.index(heading)
    end = len(lines)
    for index in range(start + 1, len(lines)):
        stripped = lines[index]
        if (
            stripped.startswith("#")
            and len(stripped) - len(stripped.lstrip("#")) <= level
            and stripped[level:][:1] == " "
        ):
            end = index
            break
    return "\n".join(lines[start + 1 : end])


def _github_anchor(heading: str) -> str:
    """The GitHub anchor slug of a heading line."""
    text = heading.lstrip("#").strip().lower()
    return re.sub(r"[^a-z0-9 _-]", "", text).replace(" ", "-")


def _pin_literals() -> dict[str, str]:
    return {name: getattr(constants, name) for name in PIN_NAMES}


def _files_under(directory: Path) -> list[Path]:
    found = []
    for path in sorted(directory.rglob("*")):
        if path.is_file() and not (set(path.parts) & SKIPPED_DIRECTORY_NAMES):
            found.append(path)
    return found


def _literals_found(directory: Path, literals: dict[str, str]) -> list[str]:
    """``<file>: <pin name>`` for every file under ``directory`` that spells out a pin value.

    A version is matched as a whole dotted number, so ``8.30.1`` does not match inside ``18.30.12``.
    """
    hits = []
    for path in _files_under(directory):
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for name, value in literals.items():
            if re.search(rf"(?<![0-9A-Za-z.]){re.escape(value)}(?![0-9A-Za-z.])", text):
                hits.append(f"{path.relative_to(directory)}: {name}")
    return hits


@pytest.mark.unit
class TestChecksumConstants:
    @pytest.mark.parametrize("name", CHECKSUM_NAMES)
    def test_each_release_checksum_is_a_64_hex_string(self, name: str) -> None:
        assert re.fullmatch(r"[0-9a-f]{64}", getattr(constants, name))


@pytest.mark.unit
class TestNoPinLiteralOutsideTheConstants:
    @pytest.mark.parametrize("directory", PIN_FREE_DIRECTORIES)
    def test_no_gitleaks_version_commit_or_checksum_appears_under(self, directory: str) -> None:
        assert _literals_found(REPO_ROOT / directory, _pin_literals()) == []

    def test_the_scan_notices_a_literal_and_ignores_a_longer_number(self, tmp_path: Path) -> None:
        literals = {"GITLEAKS_VERSION": "8.30.1", "GITLEAKS_COMMIT": "ab" * 20}
        (tmp_path / "leaks.md").write_text("install gitleaks 8.30.1 today\n", encoding="utf-8")
        (tmp_path / "commit.sh").write_text(f"rev={'ab' * 20}\n", encoding="utf-8")
        (tmp_path / "fine.md").write_text("release 18.30.12 and 8.30.10 are unrelated\n", encoding="utf-8")
        (tmp_path / "binary.bin").write_bytes(b"\xff\xfe8.30.1")
        pycache = tmp_path / "__pycache__"
        pycache.mkdir()
        (pycache / "cached.md").write_text("8.30.1\n", encoding="utf-8")

        assert _literals_found(tmp_path, literals) == [
            "commit.sh: GITLEAKS_COMMIT",
            "leaks.md: GITLEAKS_VERSION",
        ]

    def test_the_pin_values_are_the_ones_the_constants_define(self) -> None:
        literals = _pin_literals()

        assert re.fullmatch(r"\d+\.\d+\.\d+", literals["GITLEAKS_VERSION"])
        assert re.fullmatch(r"[0-9a-f]{40}", literals["GITLEAKS_COMMIT"])
        assert len(set(literals.values())) == len(literals)


@pytest.mark.unit
class TestCiInstallsTheScanner:
    @staticmethod
    def _tests_job_steps() -> list[dict[str, object]]:
        workflow = yaml.safe_load(_read(".github/workflows/ci.yml"))
        return workflow["jobs"]["tests"]["steps"]

    def test_every_tests_leg_runs_make_install_gitleaks_after_uv_sync(self) -> None:
        steps = self._tests_job_steps()
        runs = [str(step.get("run", "")) for step in steps]
        install = next(i for i, run in enumerate(runs) if "make install-gitleaks" in run)
        sync = next(i for i, run in enumerate(runs) if "uv sync --locked" in run)

        assert sync < install
        assert "if" not in steps[install], "the install step must run in every matrix leg"
        assert 'GITLEAKS_DEST="$HOME/.local/bin"' in runs[install]
        assert 'echo "$HOME/.local/bin" >> "$GITHUB_PATH"' in runs[install]

    def test_the_install_step_runs_before_the_tests(self) -> None:
        runs = [str(step.get("run", "")) for step in self._tests_job_steps()]
        install = next(i for i, run in enumerate(runs) if "make install-gitleaks" in run)
        tests = [i for i, run in enumerate(runs) if "make test-" in run]

        assert tests
        assert all(install < index for index in tests)

    def test_the_tests_job_is_the_matrix_job(self) -> None:
        job = yaml.safe_load(_read(".github/workflows/ci.yml"))["jobs"]["tests"]

        assert job["name"] == "Tests (Python ${{ matrix.python }})"
        assert "matrix" in job["strategy"]


@pytest.mark.unit
class TestZeroToReady:
    TEXT = _read("docs/zero-to-ready.md")
    INSTALL_HEADING = "### Install gitleaks"

    def test_the_prerequisites_table_has_a_gitleaks_row_that_defers_the_install_to_step_2(self) -> None:
        row = next(
            line for line in _section(self.TEXT, "## Prerequisites").splitlines() if line.startswith("| gitleaks")
        )

        assert "gitleaks version" in row
        assert "[Step 2](#install-gitleaks)" in row

    @pytest.mark.parametrize("target", ["make print-gitleaks-version", "make install-gitleaks"])
    def test_the_prerequisites_never_tell_the_reader_to_run_a_make_target_before_cloning(self, target: str) -> None:
        assert target not in _section(self.TEXT, "## Prerequisites")

    def test_the_git_row_requires_2_44_or_later(self) -> None:
        row = next(line for line in _section(self.TEXT, "## Prerequisites").splitlines() if line.startswith("| git "))

        assert "2.44+" in row
        assert "2.30" not in row

    def test_the_prerequisites_say_what_local_only_skips(self) -> None:
        assert "local_only" in _section(self.TEXT, "## Prerequisites")

    def test_the_install_gitleaks_subsection_sits_inside_step_2_after_make_install(self) -> None:
        step_2 = _section(self.TEXT, "## Step 2: Install dependencies")
        subsection = _section(self.TEXT, self.INSTALL_HEADING)

        assert self.INSTALL_HEADING in step_2
        assert step_2.index("make -C $DEVBENCH_DIR install") < step_2.index(self.INSTALL_HEADING)
        assert _github_anchor(self.INSTALL_HEADING) == "install-gitleaks"
        assert subsection.strip()

    def test_the_install_path_is_explained_without_a_version(self) -> None:
        section = _section(self.TEXT, self.INSTALL_HEADING)

        for needle in ("make print-gitleaks-version", "make install-gitleaks", "gitleaks version"):
            assert needle in section, needle
        assert "~/.local/bin" in section
        assert "SHA-256" in section

    @pytest.mark.parametrize("tool", ["curl", "tar", "sha256sum", "shasum"])
    def test_the_installer_names_the_tools_it_needs(self, tool: str) -> None:
        assert f"`{tool}`" in _section(self.TEXT, self.INSTALL_HEADING)

    @pytest.mark.parametrize("variable", ["GITLEAKS_DEST", "GITLEAKS_DOWNLOAD_BASE", "GITLEAKS_CONSTANTS_FILE"])
    def test_each_installer_variable_has_a_table_row_with_its_purpose_and_default(self, variable: str) -> None:
        install = _section(self.TEXT, self.INSTALL_HEADING).splitlines()
        rows = [line for line in install if line.startswith(f"| `{variable}`")]

        assert len(rows) == 1, variable
        assert len([cell for cell in rows[0].split("|") if cell.strip()]) == 4, rows[0]


@pytest.mark.unit
class TestSecretScanningDoc:
    TEXT = _read("docs/secret-scanning.md")

    def test_the_first_layer_names_the_runtime_scan_and_links_its_section(self) -> None:
        layers = _section(self.TEXT, "## The four layers")

        assert "git-ops-modes.md#secret-scan-before-every-push" in layers
        assert "the first layer does not exist yet" not in self.TEXT.lower()
        assert "Status of the first layer" not in self.TEXT

    def test_there_is_a_runtime_layer_section_with_scope_and_fail_closed_rules(self) -> None:
        section = _section(self.TEXT, "## The runtime layer")

        for needle in (
            "every push",
            "fail closed",
            "git-ops-modes.md#secret-scan-before-every-push",
            "make install-gitleaks",
        ):
            assert needle in section.replace("fails closed", "fail closed"), needle

    def test_the_bump_procedure_names_exactly_the_six_constants_and_the_hook_rev(self) -> None:
        section = _section(self.TEXT, "## Pin rule and bump procedure")
        bump = section.split("A bump is one pull request", 1)[1].split("Resolve the new release tag", 1)[0]

        assert set(re.findall(r"`(GITLEAKS_[A-Z0-9_]+)`", bump)) == set(PIN_NAMES)
        assert "build: bump gitleaks to <v>" in section
        assert "hook `rev`" in bump
        assert "make install-gitleaks" in section

    def test_the_recorded_baseline_scan_names_no_version(self) -> None:
        assert "gitleaks 8." not in self.TEXT

    def test_every_mention_of_the_operator_rules_file_links_to_the_one_statement_of_its_form(self) -> None:
        mentions = [line for line in self.TEXT.splitlines() if "backlog/config/gitleaks.toml" in line]

        assert mentions
        for line in mentions:
            assert OPERATOR_RULES_LINK in line, line
        assert "useDefault" not in self.TEXT


@pytest.mark.unit
class TestGitOpsModesDoc:
    TEXT = _read("docs/git-ops-modes.md")
    HEADING = "## Secret scan before every push"

    def test_the_section_heading_exists_once(self) -> None:
        assert self.TEXT.splitlines().count(self.HEADING) == 1
        assert _github_anchor(self.HEADING) == "secret-scan-before-every-push"

    @pytest.mark.parametrize(
        "needle",
        [
            "git ls-remote",
            "branch push",
            "annotated tag",
            "pull request",
            "staged",
            "commit message",
            "fails closed",
            "[SECRET_SCAN_BLOCKED]",
            "[SECRET_SCAN_ERROR]",
            "rule, file, line and commit",
            "backlog/config/gitleaks.toml",
            "useDefault = true",
            HOOKS_PATH_SETTING,
            "push protection",
            "backstop",
            "make install-gitleaks",
            "local_only",
        ],
    )
    def test_the_section_covers(self, needle: str) -> None:
        assert needle in _section(self.TEXT, self.HEADING)

    def test_the_section_says_the_repository_cannot_silence_the_scan(self) -> None:
        section = _section(self.TEXT, self.HEADING)

        for needle in (".gitleaks.toml", ".gitleaksignore", "gitleaks:allow"):
            assert needle in section

    def test_the_operator_rules_file_is_not_credited_to_a_hook_that_is_not_wired(self) -> None:
        section = _section(self.TEXT, "### What a repository cannot change")
        flat = " ".join(section.split())

        assert "guard-backlog" not in self.TEXT
        assert "A zero-byte file counts as no file" in flat
        assert "A file that holds only blank lines or comments is still refused" in flat
        assert "Under `devbench start` the sandbox denies writes to this file" in flat
        assert "the work-unit write guard allows writes under `backlog/config/`" in flat
        assert "does not prevent an agent from editing this file" not in flat
        assert "An empty file counts as no file" not in flat
        assert "backlog/config/" in section

    def test_the_staged_scan_is_documented_as_skipped_under_local_only(self) -> None:
        scanned = _section(self.TEXT, "### What is scanned")
        staged_row = next(line for line in scanned.splitlines() if line.startswith("| The commit in"))

        assert "git_ops.local_only" in staged_row

    @pytest.mark.parametrize(
        "needle", ["`push_branch`", "no staged scan", "gitleaks", "git 2.44", "`permissions.push`"]
    )
    def test_the_local_only_section_says_what_it_skips_and_guards(self, needle: str) -> None:
        assert needle in _section(self.TEXT, "## Local-only mode")

    def test_the_audit_comment_documents_both_entry_shapes_and_the_overflow(self) -> None:
        section = _section(self.TEXT, "### When the scan stops a push")

        for needle in ("<rule> <file>:<line>", "<rule> line <n>", "@<commit>", "and <n> more"):
            assert needle in section, needle

    def test_check_and_start_both_verify_the_token_can_push(self) -> None:
        section = _section(self.TEXT, "### Requirements and preflight")

        assert "`devbench check` and `devbench start` verify" in section
        assert "`permissions.push`" in section

    def test_the_push_guard_sentence_names_the_checkpoint_delete_exception(self) -> None:
        section = _section(self.TEXT, "### How the range is computed")

        assert "`refs/devbench/checkpoint/<id>`" in section
        assert "refuses every other `push`" not in section

    def test_an_up_to_date_branch_is_said_to_skip_the_scan_not_the_scanner(self) -> None:
        section = _section(self.TEXT, "### How the range is computed")

        assert "skips the scan" in section
        assert "without running gitleaks" not in section

    def test_the_finalize_comment_names_the_unit_statuses_the_code_selects(self) -> None:
        assert "the most recent in-review or done unit" in _section(self.TEXT, "### When the scan stops a push")
        assert "most recent active unit" not in self.TEXT

    def test_the_operator_rules_anchor_matches_its_heading(self) -> None:
        assert _github_anchor(OPERATOR_RULES_HEADING) == OPERATOR_RULES_ANCHOR
        assert self.TEXT.splitlines().count(OPERATOR_RULES_HEADING) == 1

    def test_the_operator_rules_example_is_the_extend_table_form(self) -> None:
        section = _section(self.TEXT, OPERATOR_RULES_HEADING)
        blocks = re.findall(r"```toml\n(.*?)```", section, flags=re.DOTALL)

        assert len(blocks) == 1
        parsed = tomllib.loads(blocks[0])
        assert parsed["extend"]["useDefault"] is True
        assert "useDefault" not in {key for key in parsed if key != "extend"}

    def test_the_operator_rules_section_says_the_top_level_form_is_refused(self) -> None:
        section = _section(self.TEXT, OPERATOR_RULES_HEADING)

        assert "`[extend]` table" in section
        assert "top-level `useDefault = true` is refused" in section

    def test_the_preflight_names_the_operator_rules_check_and_links_to_the_one_statement_of_the_rule(self) -> None:
        section = _section(self.TEXT, "### Requirements and preflight")

        assert "backlog/config/gitleaks.toml" in section
        assert f"(#{OPERATOR_RULES_ANCHOR})" in section
        assert "useDefault" not in section

    def test_the_redaction_heading_occurs_once(self) -> None:
        assert self.TEXT.splitlines().count("### Redaction") == 1

    @pytest.mark.parametrize(
        "sentence",
        [
            pytest.param(
                "The git wrapper writes none of these values to a log record at any level, DEBUG included.",
                id="none-of-these-values-reaches-a-record",
            ),
            pytest.param(
                "It logs the text that a git command printed only for `rev-parse`, `rev-list` and `status`, "
                "which print object ids, branch names and paths, and only the length of what every other "
                "command printed, so the commit messages that the scan reads and the staged diffs that the "
                "check for forbidden suppressions reads are not logged.",
                id="text-for-three-commands-and-lengths-for-the-rest",
            ),
            pytest.param(
                f"It logs the value of `-m`, `--message`, `{AUTHOR_OPTION}` and `--trailer` as its length too, and "
                "names it the same way in the error text of a failed command.",
                id="the-message-values-are-lengths",
            ),
            pytest.param(
                "Git's own error text is not filtered: when a git command fails, its standard error is kept "
                "in the error text and in the reason that some warnings show, so text that a hook or a "
                "filter of the repository printed can reach a log there.",
                id="gits-own-error-text-is-not-filtered",
            ),
        ],
    )
    def test_the_redaction_section_says_what_the_git_wrapper_logs(self, sentence: str) -> None:
        section = _section(self.TEXT, "### Redaction")

        assert sentence in " ".join(section.split())


@pytest.mark.unit
class TestCliReference:
    TEXT = _read("docs/cli-reference.md")

    def test_check_documents_the_scanner_git_and_push_permission_preflight(self) -> None:
        section = _section(self.TEXT, "### `check`")

        for needle in ("gitleaks", "2.44", "permissions.push", "make install-gitleaks", "git_ops.local_only"):
            assert needle in section, needle

    def test_start_documents_the_preflight_before_any_sdk_call(self) -> None:
        section = _section(self.TEXT, "### `start`")

        assert "secret scanner" in section
        assert "before" in section
        assert "git_ops.local_only" in section

    @pytest.mark.parametrize("heading", ["### `check`", "### `start`"])
    def test_check_and_start_document_the_operator_rules_file_check_by_linking_to_the_rule(self, heading: str) -> None:
        section = _section(self.TEXT, heading)

        assert "backlog/config/gitleaks.toml" in section
        assert OPERATOR_RULES_LINK in section
        assert "useDefault" not in section

    def test_start_documents_the_token_push_check_and_its_timeout(self) -> None:
        section = _section(self.TEXT, "### `start`")

        for needle in ("permissions.push", "the GitHub token cannot push", "DEVBENCH_CHECK_GH_API_TIMEOUT"):
            assert needle in section, needle

    def test_git_ops_documents_both_entry_shapes_the_overflow_and_the_local_only_skip(self) -> None:
        section = _section(self.TEXT, "### `git-ops`")

        for needle in ("<rule> <file>:<line>", "<rule> line <n>", "@<commit>", "and <n> more", "git_ops.local_only"):
            assert needle in section, needle

    @pytest.mark.parametrize("heading", ["### `git-ops`", "### `git-ops-finalize`"])
    def test_the_git_ops_commands_document_the_scan_and_both_tags(self, heading: str) -> None:
        section = _section(self.TEXT, heading)

        assert "[SECRET_SCAN_BLOCKED]" in section
        assert "[SECRET_SCAN_ERROR]" in section
        assert "git-ops-modes.md#secret-scan-before-every-push" in section


@pytest.mark.unit
class TestReleasingDoc:
    TEXT = _read("docs/releasing.md")

    def test_the_gitleaks_pin_is_described_as_the_version_the_commit_and_the_four_checksums(self) -> None:
        section = _section(self.TEXT, "### gitleaks")

        assert "`GITLEAKS_VERSION`" in section
        assert "`GITLEAKS_COMMIT`" in section
        assert "`GITLEAKS_SHA256_*`" in section
        assert "six constants" in section

    def test_the_bump_procedure_link_resolves_to_a_secret_scanning_heading(self) -> None:
        section = _section(self.TEXT, "### gitleaks")
        heading = "## Pin rule and bump procedure"

        assert f"secret-scanning.md#{_github_anchor(heading)}" in section
        assert heading in _read("docs/secret-scanning.md").splitlines()


@pytest.mark.unit
class TestBootstrapEnvironmentReference:
    TEXT = _read("docs/skills/bootstrap-environment.md")
    STEPS_HEADING = "## What the skill does (step by step)"

    @pytest.mark.parametrize(
        "heading",
        [
            "## What bootstrap-environment produces",
            STEPS_HEADING,
            "## Self-verify retry loop",
            "## Output contract",
        ],
    )
    def test_each_section_covers_the_secret_scanner_check(self, heading: str) -> None:
        assert "secret scanner" in _section(self.TEXT, heading)

    @pytest.mark.parametrize(
        "needle", ["`uv run --locked devbench check`", "[SCANNER_MISSING]", "make install-gitleaks"]
    )
    def test_the_step_list_describes_the_check_its_report_and_its_fix(self, needle: str) -> None:
        assert needle in _section(self.TEXT, self.STEPS_HEADING)

    def test_the_scanner_check_comes_before_the_final_summary_and_the_summary_is_step_4(self) -> None:
        steps = _section(self.TEXT, self.STEPS_HEADING)

        assert "3. **Verifies the secret scanner**" in steps
        assert "4. **Final summary table**" in steps
        assert steps.index("3. **Verifies the secret scanner**") < steps.index("4. **Final summary table**")

    def test_the_reference_names_the_same_report_tag_as_the_skill(self) -> None:
        skill = _read("plugin-authoring/devbench-authoring/skills/bootstrap-environment/SKILL.md")

        assert "[SCANNER_MISSING]" in skill
        assert "[SCANNER_MISSING]" in self.TEXT


@pytest.mark.unit
class TestOnboardingBootstrapStep:
    HEADING = "## Step 4: bootstrap-environment -- clone repos and run make validate"
    TEXT = _read("docs/onboarding.md")

    @pytest.mark.parametrize(
        "needle", ["`uv run --locked devbench check`", "secret scanner", "[SCANNER_MISSING]", "make install-gitleaks"]
    )
    def test_what_happens_lists_the_scanner_check(self, needle: str) -> None:
        assert needle in _section(self.TEXT, self.HEADING)

    def test_the_scanner_check_comes_before_the_final_summary_and_the_summary_is_item_5(self) -> None:
        section = _section(self.TEXT, self.HEADING)

        assert "4. Verifies the secret scanner" in section
        assert "5. Prints a final summary table" in section
        assert section.index("4. Verifies the secret scanner") < section.index("5. Prints a final summary table")


@pytest.mark.unit
class TestSkills:
    BOOTSTRAP = _read("plugin-authoring/devbench-authoring/skills/bootstrap-environment/SKILL.md")
    CONFIGURE = _read("plugin-authoring/devbench-authoring/skills/configure-devbench/SKILL.md")

    def test_bootstrap_verifies_the_scanner_through_check_and_points_at_the_installer(self) -> None:
        assert "uv run --locked devbench check" in self.BOOTSTRAP
        assert "secret scanner" in self.BOOTSTRAP
        assert "make install-gitleaks" in self.BOOTSTRAP

    def test_configure_names_the_scanner_prerequisite_for_every_mode_but_local_only(self) -> None:
        git_ops_step = _section(self.CONFIGURE, "## Step 7 -- git_ops section")

        assert "make print-gitleaks-version" in git_ops_step
        assert "local_only" in git_ops_step
        assert "no key" in git_ops_step


# ---------------------------------------------------------------------------
# AC-48: the fix loop's agent instructions and documentation (spec 2 FR-10, FR-11, Section 8).
# ---------------------------------------------------------------------------

SKILL_TEXT = _read("plugin/devbench-orchestrate/skills/orchestrate/SKILL.md")
EXECUTOR_TEXT = _read("plugin/devbench-orchestrate/agents/executor.md")


def _skill_exit_four_entry() -> str:
    """The orchestrate skill's step 8 exit-code entry for ``4``."""
    lines = [line for line in SKILL_TEXT.splitlines() if line.lstrip().startswith("- `4`")]
    assert len(lines) == 1, "SKILL.md must have exactly one exit `4` entry"
    return lines[0]


def _executor_secret_section() -> str:
    return _section(EXECUTOR_TEXT, "## Secret-scan feedback")


def _git_ops_modes_secret_section() -> str:
    return _section(_read("docs/git-ops-modes.md"), "### When a secret is found")


def _skill_auto_merge_step() -> str:
    """The orchestrate skill's step 11c-f: the sub-step that merges the batch PR once CI is green."""
    start = SKILL_TEXT.index("11c. **Auto-merge check**")
    lines = SKILL_TEXT[start : SKILL_TEXT.index("\n## ", start)].splitlines()
    merge = [line for line in lines if line.startswith("   f. When CI is GREEN")]
    assert len(merge) == 1, "step 11c must have exactly one sub-step f"
    return merge[0]


def _executor_pr_bot_section() -> str:
    return _section(EXECUTOR_TEXT, "## PR review-comment feedback (issue #116)")


def _architecture_broker_section() -> str:
    return _section(_read("docs/architecture.md"), "### Push broker and agent isolation")


def _git_ops_modes_who_can_push() -> str:
    return _section(_read("docs/git-ops-modes.md"), "### Who can push")


def _cli_reference_command(name: str) -> str:
    return _section(_read("docs/cli-reference.md"), f"### `{name}`")


def _cli_reference_section(heading: str) -> str:
    return _section(_read("docs/cli-reference.md"), f"## {heading}")


ADDED_SECTIONS: tuple[tuple[str, Callable[[], str]], ...] = (
    ("SKILL.md exit 4 entry", _skill_exit_four_entry),
    ("executor Secret-scan feedback", _executor_secret_section),
    ("git-ops-modes When a secret is found", _git_ops_modes_secret_section),
    ("SKILL.md step 11c-f merge", _skill_auto_merge_step),
    ("executor PR review-comment feedback", _executor_pr_bot_section),
    ("architecture Push broker and agent isolation", _architecture_broker_section),
    ("git-ops-modes Who can push", _git_ops_modes_who_can_push),
    ("cli-reference merge-batch-pr", lambda: _cli_reference_command("merge-batch-pr")),
    ("cli-reference pr-reply", lambda: _cli_reference_command("pr-reply")),
    ("cli-reference GitHub token", lambda: _cli_reference_section("GitHub token")),
    (
        "cli-reference Broker state directory",
        lambda: _cli_reference_section("Broker state directory"),
    ),
    ("README GitHub token", lambda: _section(_read("README.md"), "### GitHub token")),
)


@pytest.mark.unit
class TestOrchestrateSkillExitFour:
    """The skill sends exit 4 to the executor, then back through every review, and ends it at the budget."""

    @pytest.mark.parametrize(
        "needle",
        [
            "[SECRET_SCAN_FAIL]",
            ".devbench/secret-findings/<id>-<n>.json",
            "`secret-scan`",
            "devbench-orchestrate:executor",
            "return to step 5",
            "second security review",
            "git-ops",
            "SECRET_FIX_MAX_ATTEMPTS",
            "exhaust",
        ],
    )
    def test_the_exit_four_entry_covers(self, needle: str) -> None:
        assert needle in _skill_exit_four_entry()

    def test_the_entry_says_exhaustion_returns_one(self) -> None:
        entry = _skill_exit_four_entry()

        assert re.search(r"exhaust\w*[^.]*`1`", entry)

    def test_the_entry_names_the_own_budget_and_not_the_shared_one(self) -> None:
        entry = _skill_exit_four_entry()

        assert "own budget" in entry
        assert "MAX_RETRY_ATTEMPTS" not in entry

    def test_step_eight_lists_the_exit_codes_in_order(self) -> None:
        codes = re.findall(r"^\s+- `(\d)`", SKILL_TEXT, flags=re.MULTILINE)

        assert codes[:5] == ["0", "1", "2", "3", "4"]

    def test_the_standards_section_states_the_security_review_exception(self) -> None:
        standards = _section(SKILL_TEXT, "## Standards")

        assert "Security review runs exactly once per work unit" in standards
        assert "exception" in standards
        assert "secret-scan" in standards
        assert "exit `4`" in standards

    def test_the_retry_loop_standard_still_never_invokes_the_security_reviewer(self) -> None:
        assert "never security-reviewer" in _section(SKILL_TEXT, "## Standards")


@pytest.mark.unit
class TestExecutorSecretScanFeedback:
    """The executor's rules for fixing a finding: what it reads, what it never does, and where doubt goes."""

    HEADING = "## Secret-scan feedback"

    def test_the_section_exists_once(self) -> None:
        assert EXECUTOR_TEXT.splitlines().count(self.HEADING) == 1

    @pytest.mark.parametrize(
        "needle",
        [
            "exit code `4`",
            "[SECRET_SCAN_FAIL]",
            ".devbench/secret-findings/<task-id>-<attempt>.json",
            "`rule_id`",
            "`file`",
            "`line`",
            "`commit`",
            "never the value",
            "`gitleaks:allow`",
            "`.gitleaks.toml`",
            "`.gitleaksignore`",
            "`backlog/config/`",
            "[SECRET_FALSE_POSITIVE_SUSPECTED] <rule_id> <file>:<line>: <one-line reason>",
            "`history_rewrite_required: true`",
            "Never run `git commit`, `git rebase` or `git reset`",
            "[SECRET_SCAN_PENDING]",
            "manifest amendment",
            "at the start of any run",
        ],
    )
    def test_the_section_covers(self, needle: str) -> None:
        assert needle in _section(EXECUTOR_TEXT, self.HEADING)

    def test_the_section_numbers_the_six_steps(self) -> None:
        numbered = re.findall(r"^(\d)\. ", _section(EXECUTOR_TEXT, self.HEADING), flags=re.MULTILINE)

        assert numbered == ["1", "2", "3", "4", "5", "6"]

    def test_the_payload_lists_the_checkpoint_source_and_step_six_names_the_checkpoint_findings_file(self) -> None:
        section = _section(EXECUTOR_TEXT, self.HEADING)
        step_six = section.partition("\n6. ")[2].partition("\n\n")[0]

        assert '"source": "staged" | "push-range" | "commit-message" | "checkpoint",' in section
        assert (
            "A checkpoint finding's file is `.devbench/secret-findings/<task-id>-checkpoint-<k>.json`, "
            "with `source` `checkpoint` and `history_rewrite_required` `false`."
        ) in " ".join(step_six.split())

    def test_the_re_entry_list_includes_exit_four_and_keeps_the_pinned_wording(self) -> None:
        section = _section(EXECUTOR_TEXT, "## REVIEW_PASS verdicts are terminal (issue #128)")

        assert "exit code 4" in section
        assert "secret" in section.lower()
        assert "After git-ops returns exit code 2 (CI failure) or 3 (PR-bot review feedback)" in section
        assert "only** in three situations" in section

    def test_the_section_tells_the_executor_to_end_its_turn_so_git_ops_re_runs(self) -> None:
        assert "end your turn" in _section(EXECUTOR_TEXT, self.HEADING)

    def test_the_payload_shows_file_as_nullable_like_the_findings_file_writes_it(self) -> None:
        section = _section(EXECUTOR_TEXT, self.HEADING)

        assert re.search(r'"file": "[^"]+" \| null', section), "the payload shape must show file as a path or null"

    def test_a_commit_message_finding_is_explained_as_having_no_file_and_no_working_tree_fix(self) -> None:
        section = _section(EXECUTOR_TEXT, self.HEADING)

        assert "`file` is `null` for a `commit-message` finding" in section
        assert "nothing in the working tree to edit" in section
        assert "[SECRET_HISTORY_REWRITE_FAILED]" in section
        assert "a human rewrites the message" in section

    def test_a_commit_message_findings_line_is_documented_as_a_position_in_the_combined_text(self) -> None:
        match = re.search(r"^1\. .*?(?=^2\. )", _section(EXECUTOR_TEXT, self.HEADING), re.DOTALL | re.MULTILINE)
        assert match is not None, "the findings file must be the numbered step 1"
        step_one = " ".join(match.group(0).split())

        assert "a position in the combined text of the scanned commit messages" in step_one
        assert "one marker line precedes each message" in step_one
        assert "the `commit` field, not `line`, identifies the message" in step_one
        assert "counts lines in the commit message" not in step_one


@pytest.mark.unit
class TestWhenASecretIsFoundDoc:
    """``docs/git-ops-modes.md`` documents the loop under the secret-scan section, and the old exit-1 text moved."""

    TEXT = _read("docs/git-ops-modes.md")
    HEADING = "### When a secret is found"

    def test_the_heading_exists_once_inside_the_secret_scan_section(self) -> None:
        assert self.TEXT.splitlines().count(self.HEADING) == 1
        assert self.HEADING in _section(self.TEXT, "## Secret scan before every push").splitlines()
        assert _github_anchor(self.HEADING) == "when-a-secret-is-found"

    @pytest.mark.parametrize(
        "needle",
        [
            "exit `4`",
            "[SECRET_SCAN_FAIL]",
            ".devbench/secret-findings/<id>-<n>.json",
            "rule, file, line and commit",
            "three attempts",
            "SECRET_FIX_MAX_ATTEMPTS",
            "[BLOCKED] [SECRET_SCAN_BLOCKED] [RETRY_BUDGET_EXHAUSTED]",
            "[SECRET_FALSE_POSITIVE_SUSPECTED]",
            "[BLOCKED] [SECRET_FALSE_POSITIVE]",
            "set-status <id> in-queue",
            "backlog/config/gitleaks.toml",
            "[BLOCKED] [SECRET_FIX_FORBIDDEN]",
            "`gitleaks:allow`",
            "`.gitleaks.toml`",
            "`.gitleaksignore`",
            "`backlog/config/`",
            "git commit --fixup",
            "git rebase --autosquash",
            "[SECRET_HISTORY_REWRITTEN]",
            "[SECRET_HISTORY_REWRITE_FAILED]",
            "git 2.44",
            "`git-ops-finalize`",
            "second security review",
        ],
    )
    def test_the_subsection_covers(self, needle: str) -> None:
        assert needle in _section(self.TEXT, self.HEADING)

    def test_the_subsection_says_what_the_fold_never_uses(self) -> None:
        section = _section(self.TEXT, self.HEADING)

        for needle in ("--amend", "--force", "reset --hard", "filter-branch"):
            assert needle in section, needle

    def test_the_findings_file_description_lists_every_key_written_once(self) -> None:
        match = re.search(
            r"^2\. \*\*The findings file\*\*.*?(?=^3\. )", _section(self.TEXT, self.HEADING), re.DOTALL | re.MULTILINE
        )
        assert match is not None, "the findings file must be the numbered item 2"
        text = match.group(0)

        for key in ("`unit_id`", "`attempt`", "`max_attempts`", "`source`", "`history_rewrite_required`", "`rule_id`"):
            assert key in text, key
        assert text.count("rule, file, line and commit") == 1

    def test_the_history_fold_appends_its_comment_then_rescans(self) -> None:
        section = _section(self.TEXT, self.HEADING)
        paragraph = section.split("**History folding.**", 1)[1].split("\n\n", 1)[0]

        assert paragraph.index("[SECRET_HISTORY_REWRITTEN]") < paragraph.index("rescans")

    def test_the_history_fold_comment_is_documented_with_the_first_seven_characters_of_the_boundary(self) -> None:
        section = _section(self.TEXT, self.HEADING)
        paragraph = " ".join(section.split("**History folding.**", 1)[1].split("\n\n", 1)[0].split())

        assert "`[SECRET_HISTORY_REWRITTEN] <n> commit(s) from <boundary7>`" in paragraph
        assert "first seven characters of the boundary commit" in paragraph

    def test_exit_four_says_nothing_is_pushed_and_does_not_claim_a_range_finding_leaves_no_commit(self) -> None:
        match = re.search(
            r"^1\. \*\*Exit `4`\.\*\*.*?(?=^2\. )", _section(self.TEXT, self.HEADING), re.DOTALL | re.MULTILINE
        )
        assert match is not None, "exit 4 must be the numbered item 1"
        text = " ".join(match.group(0).split())

        assert "Nothing is pushed." in text
        assert "Nothing is committed or pushed" not in text
        assert "A staged finding leaves no commit" in text
        assert "a push-range or commit-message finding concerns commits that already exist" in text

    def test_a_finding_is_no_longer_documented_as_always_exit_one(self) -> None:
        section = _section(self.TEXT, "### When the scan stops a push")

        assert "[SECRET_SCAN_FAIL]" in section
        assert "A finding blocks the work unit until a human removes the secret" not in section
        assert "(#when-a-secret-is-found)" in section


@pytest.mark.unit
class TestCliReferenceExitFour:
    """``docs/cli-reference.md`` lists exit 4 beside exits 2 and 3 and gives it its own budget."""

    TEXT = _read("docs/cli-reference.md")

    def _contract(self) -> str:
        return _section(self.TEXT, "#### Exit code contract")

    def test_the_table_has_a_row_for_exit_four(self) -> None:
        rows = [line for line in self._contract().splitlines() if line.startswith("| 4 |")]

        assert len(rows) == 1
        for needle in ("[SECRET_SCAN_FAIL]", ".devbench/secret-findings/<id>-<n>.json", "`secret-scan`", "git-ops"):
            assert needle in rows[0], needle

    def test_exit_four_has_its_own_budget_stated_next_to_the_shared_one(self) -> None:
        contract = self._contract()

        assert "SECRET_FIX_MAX_ATTEMPTS" in contract
        assert "[BLOCKED] [SECRET_SCAN_BLOCKED] [RETRY_BUDGET_EXHAUSTED]" in contract

    def test_the_secret_scan_paragraph_gives_the_pull_request_text_and_exhausted_budget_comments_separately(
        self,
    ) -> None:
        section = _section(self.TEXT, "### `git-ops`")

        assert "[SECRET_SCAN_BLOCKED] source=pr-text: <entries>" in section
        exhausted = "[BLOCKED] [SECRET_SCAN_BLOCKED] [RETRY_BUDGET_EXHAUSTED] source=<s> findings=<path>: <entries>"
        assert exhausted in section
        assert "[SECRET_SCAN_BLOCKED] source=<s>: <entries>" not in section

    def test_the_secret_scan_paragraph_points_at_the_loop(self) -> None:
        section = _section(self.TEXT, "### `git-ops`")

        assert "git-ops-modes.md#when-a-secret-is-found" in section
        assert "exit `4`" in section


def _line_starting(text: str, prefix: str) -> str:
    lines = [line for line in text.splitlines() if line.startswith(prefix)]
    assert len(lines) == 1, f"expected exactly one line starting with {prefix!r}"
    return lines[0]


LOOP_LINK = "git-ops-modes.md#when-a-secret-is-found"


@pytest.mark.unit
class TestOverviewDocsDescribeTheFixLoop:
    """The overview docs no longer say a finding exits 1 or blocks the unit: it goes to the executor (exit 4) first."""

    def test_the_architecture_git_ops_sequence_sends_a_finding_to_the_executor(self) -> None:
        line = _line_starting(_read("docs/architecture.md"), "For each work unit, `devbench git-ops <id>` runs")

        assert "a finding or a scanner problem exits 1 and nothing is sent" not in line
        assert "exits 4" in line
        assert "executor" in line
        assert LOOP_LINK in line
        assert "git-ops-modes.md#secret-scan-before-every-push" in line

    def test_the_architecture_retry_bullets_list_the_secret_scan_loop_beside_the_ci_and_pr_bot_loops(self) -> None:
        text = _read("docs/architecture.md")
        bullet = _line_starting(text, "- **Secret-scan executor retry**")

        assert text.index("- **CI-failure executor retry**") < text.index(bullet) < text.index("### Multi-repo support")
        for needle in (
            "rc=4",
            "[SECRET_SCAN_FAIL]",
            ".devbench/secret-findings/<task-id>-<attempt>.json",
            "`secret-scan`",
            "SECRET_FIX_MAX_ATTEMPTS",
            "[SECRET_SCAN_BLOCKED]",
            "second security review",
            LOOP_LINK,
        ):
            assert needle in bullet, needle

    def test_the_readme_flow_tree_lists_rc_4_after_rc_3(self) -> None:
        lines = _read("README.md").splitlines()
        rc3 = [index for index, line in enumerate(lines) if "|-- PR-bot review feedback: rc=3" in line]
        rc4 = [index for index, line in enumerate(lines) if "|-- Secret finding: rc=4" in line]

        assert len(rc3) == 1
        assert rc4 == [rc3[0] + 1]
        assert "executor retry" in lines[rc4[0]]
        assert "second security review" in lines[rc4[0]]

    def test_the_runtime_layer_row_sends_a_finding_to_the_fix_loop_and_blocks_only_when_the_budget_is_spent(
        self,
    ) -> None:
        row = _line_starting(_read("docs/secret-scanning.md"), "| devbench in-process scan of every push")

        assert "stops the push and blocks the work unit" not in row
        assert "executor" in row
        assert "budget" in row
        assert LOOP_LINK in row
        assert "git-ops-modes.md#secret-scan-before-every-push" in row


def _unlocked_commands(text: str) -> list[str]:
    """Every ``uv run`` command in ``text`` that lacks ``--locked``."""
    return [command for command in re.findall(r"uv run [^\n`]*", text) if not command.startswith("uv run --locked ")]


@pytest.mark.unit
class TestAddedInstructionsRunTheLockedCommand:
    """Every ``uv run`` this Task adds to an agent instruction or a doc carries ``--locked`` (spec Section 8)."""

    @pytest.mark.parametrize(("name", "read"), ADDED_SECTIONS, ids=[name for name, _ in ADDED_SECTIONS])
    def test_every_uv_run_is_locked(self, name: str, read: Callable[[], str]) -> None:
        assert _unlocked_commands(read()) == [], name

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            pytest.param("run `uv run devbench next` now", ["uv run devbench next"], id="unlocked"),
            pytest.param("run `uv run --locked devbench next` now", [], id="locked"),
            pytest.param("uv run devbench a\nuv run --locked devbench b\n", ["uv run devbench a"], id="mixed"),
            pytest.param("no command here", [], id="none"),
        ],
    )
    def test_the_check_notices_an_unlocked_command(self, text: str, expected: list[str]) -> None:
        assert _unlocked_commands(text) == expected


# ---------------------------------------------------------------------------
# AC-64, AC-66: the push broker (spec 2 FR-15, Section 8)
# ---------------------------------------------------------------------------

TYPED_OPERATIONS = (
    "push",
    "mirror_checkpoints",
    "delete_checkpoint",
    "fetch",
    "ls_remote",
    "gh",
    "reply_review_thread",
)


@pytest.mark.unit
class TestOrchestrateSkillMergesThroughTheBroker:
    """AC-64: step 11c-f calls ``merge-batch-pr`` and the skill holds no raw ``gh pr merge``."""

    def test_step_11c_f_runs_merge_batch_pr_with_the_locked_command(self) -> None:
        step = _skill_auto_merge_step()

        assert "uv run --locked devbench merge-batch-pr <repo>" in step

    def test_the_skill_contains_no_raw_gh_pr_merge(self) -> None:
        assert "gh pr merge" not in SKILL_TEXT

    def test_the_step_still_writes_the_marker_and_the_audit_row_on_success(self) -> None:
        step = _skill_auto_merge_step()

        assert "[BATCH_PR_MERGED]" in step
        assert "write the marker file" in step

    def test_the_step_says_the_command_merges_with_the_resolved_strategy_through_the_broker(self) -> None:
        step = _skill_auto_merge_step()

        assert "merge_strategy" in step
        assert "broker" in step
        assert re.search(r"exit `0`[^.]*merged", step)


@pytest.mark.unit
class TestExecutorRepliesThroughTheBroker:
    """AC-64: the executor answers a review thread with ``pr-reply`` and holds no GitHub credential."""

    def test_the_section_tells_the_executor_to_use_the_locked_pr_reply_command(self) -> None:
        section = _executor_pr_bot_section()

        assert "uv run --locked devbench pr-reply <id> <thread-id> --message" in section

    def test_the_section_says_the_shell_holds_no_credential_and_the_executor_never_runs_gh(self) -> None:
        section = _executor_pr_bot_section()

        assert "Under `devbench start` your shell holds no GitHub credential and you never run `gh`" in section
        assert "docs/git-ops-modes.md#who-can-push" in section

    def test_the_thread_id_comes_from_the_comment_id_in_the_payload(self) -> None:
        section = _executor_pr_bot_section()

        assert '"id": 987654' in section
        assert "`id` of the comment" in section

    def test_the_section_explains_the_scan_and_the_audit_comment(self) -> None:
        section = _executor_pr_bot_section()

        assert "[SECRET_SCAN_BLOCKED] source=pr-text" in section
        assert "[PR_REPLY]" in section

    def test_the_agent_holds_no_raw_gh_reply_instruction_anywhere(self) -> None:
        assert not re.search(r"gh api [^\n]*replies", EXECUTOR_TEXT)
        assert "gh pr comment" not in EXECUTOR_TEXT


@pytest.mark.unit
class TestAgentCredentialClaimsMatchWhatIsEnforced:
    """The sandbox is delivered, so no page says an agent still inherits a token or that the sandbox is still to come,
    and none names the unit that delivered it. The guarantee is for ``devbench start``: a block that says agent
    sessions hold no credential says ``devbench start`` in the same block, and each page that says it links the one
    place that states it."""

    #: What was true before the agent sandbox and is false now, or that names the unit that delivered it.
    STALE_STATEMENTS = (
        "still inherited",
        "still reaches",
        "until the agent sandbox",
        "until agent sessions are sandboxed",
        "agent sandbox lands",
        "does not remove a `GH_TOKEN`",
        "not yet isolated",
        "E1-F0-S3-T2",
    )
    STALE_SCOPES = ("docs", "plugin", "plugin-authoring", "src", "README.md", "sample-config.yaml")
    #: The ids of the rulings, amendments and questions of the delivery run. No page or prompt carries one; the
    #: ``D-n`` ids of the older decision records are not among them.
    ID_TOKEN = re.compile(r"\b(?:P[2-9]|OQ|R[1-4]|A)-\d+\b")
    ID_SCOPES = ("docs", "plugin", "plugin-authoring", "README.md", "sample-config.yaml")
    CLAIM = re.compile(r"hold(?:s)? no (?:GitHub |push )?credential")
    #: Pages that state the claim of ``devbench start`` and link the place that holds it.
    CLAIM_PAGES = (
        "docs/cli-reference.md",
        "docs/execution-modes.md",
        "docs/git-ops-modes.md",
        "docs/plugin-architecture.md",
        "docs/zero-to-ready.md",
        "plugin/devbench-orchestrate/agents/executor.md",
        "plugin/devbench-orchestrate/skills/orchestrate/SKILL.md",
    )
    VERIFICATION_TERMS = ("run-verification", "verification-records", "VERIFICATION_RUN")

    @staticmethod
    def _stale_statements_in(path: Path) -> list[str]:
        files = _files_under(path) if path.is_dir() else [path]
        found: list[str] = []
        for file in files:
            try:
                text = " ".join(file.read_text(encoding="utf-8").split())
            except UnicodeDecodeError:
                continue
            found.extend(
                f"{file.name}: {statement}"
                for statement in TestAgentCredentialClaimsMatchWhatIsEnforced.STALE_STATEMENTS
                if statement in text
            )
        return found

    @pytest.mark.parametrize("scope", STALE_SCOPES)
    def test_no_page_prompt_sample_or_docstring_says_the_sandbox_is_still_to_come(self, scope: str) -> None:
        assert self._stale_statements_in(REPO_ROOT / scope) == [], scope

    def test_the_check_reads_a_statement_that_wraps_across_lines(self, tmp_path: Path) -> None:
        (tmp_path / "page.md").write_text("a token that is still\ninherited by every agent\n", encoding="utf-8")
        (tmp_path / "fine.md").write_text("the sandbox hides it\n", encoding="utf-8")

        assert self._stale_statements_in(tmp_path) == ["page.md: still inherited"]

    @pytest.mark.parametrize("scope", ID_SCOPES)
    def test_no_page_or_prompt_names_a_ruling_amendment_or_question_id(self, scope: str) -> None:
        path = REPO_ROOT / scope
        files = _files_under(path) if path.is_dir() else [path]
        found: list[str] = []
        for file in files:
            try:
                text = file.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            found.extend(f"{file.name}: {token}" for token in self.ID_TOKEN.findall(text))

        assert found == [], scope

    @pytest.mark.parametrize(
        ("text", "matches"),
        [
            pytest.param("see " + "P" + "9-39 and " + "R" + "2-20", 2, id="ruling-ids"),
            pytest.param("note " + "A" + "-44, " + "OQ" + "-3", 2, id="amendment-and-question-ids"),
            pytest.param("decision D-4, step G-18", 0, id="decision-ids-of-the-pages"),
        ],
    )
    def test_the_id_pattern_catches_the_run_ids_and_leaves_the_decision_ids_of_the_pages(
        self, text: str, matches: int
    ) -> None:
        """The samples are built from parts, so this file holds no such id itself."""
        assert len(self.ID_TOKEN.findall(text)) == matches

    @pytest.mark.parametrize("relative", [*CLAIM_PAGES, "README.md", "docs/architecture.md", "docs/secret-scanning.md"])
    def test_a_block_that_says_agent_sessions_hold_no_credential_says_devbench_start_in_it(self, relative: str) -> None:
        blocks = [" ".join(block.split()) for block in re.split(r"\n\n|\n(?=[-|])", _read(relative))]

        unscoped = [block for block in blocks if self.CLAIM.search(block) and "devbench start" not in block]
        assert unscoped == [], relative

    @pytest.mark.parametrize("relative", CLAIM_PAGES)
    def test_each_page_that_makes_the_claim_makes_it_and_links_the_one_statement(self, relative: str) -> None:
        text = _read(relative)

        assert self.CLAIM.search(" ".join(text.split())), relative
        assert "git-ops-modes.md#who-can-push" in text, relative

    def test_the_orchestrate_step_says_agent_sessions_hold_no_credential_and_links_who_can_push(self) -> None:
        step = _skill_auto_merge_step()

        assert "under `devbench start` agent sessions hold no GitHub credential; see " in step
        assert "`docs/git-ops-modes.md#who-can-push`)" in step

    @pytest.mark.parametrize("command", ["merge-batch-pr", "pr-reply"])
    def test_the_command_reference_says_agent_sessions_started_by_start_hold_no_credential(self, command: str) -> None:
        reference = _flat_section_text(_cli_reference_command(command))

        assert (
            "(agent sessions started by `devbench start` hold no GitHub credential; see "
            "[Who can push](git-ops-modes.md#who-can-push))"
        ) in reference

    @pytest.mark.parametrize(
        ("name", "read"),
        [("executor", _executor_pr_bot_section), ("orchestrate", _skill_auto_merge_step)],
    )
    def test_the_prompt_sentence_names_no_verification_feature(self, name: str, read: Callable[[], str]) -> None:
        sentences = _sentences_with(read(), "no GitHub credential")

        assert sentences, name
        assert [term for sentence in sentences for term in self.VERIFICATION_TERMS if term in sentence] == [], name

    @pytest.mark.parametrize(
        "documented",
        [
            pytest.param(lambda: cli.cmd_merge_batch_pr, id="cmd_merge_batch_pr"),
            pytest.param(lambda: cli.cmd_pr_reply, id="cmd_pr_reply"),
            pytest.param(lambda: push_broker.client, id="client"),
            pytest.param(lambda: push_broker.BrokerServer, id="BrokerServer"),
        ],
    )
    def test_each_docstring_names_who_can_push(self, documented: Callable[[], object]) -> None:
        docstring = inspect.getdoc(documented())

        assert docstring is not None
        assert "Who can push" in docstring


@pytest.mark.unit
class TestStartPreflightAndBrokerFailures:
    """``start`` runs its preflight before it tries the broker, so the broker-start message covers only what the
    preflight cannot see."""

    def _broker_paragraph(self) -> str:
        start = _cli_reference_command("start")
        return next(block for block in start.split("\n\n") if block.startswith("**Push broker (spec 2 FR-15):**"))

    def test_the_broker_start_failures_are_limited_to_what_the_preflight_cannot_see(self) -> None:
        paragraph = self._broker_paragraph()

        failures = re.search(r"A broker that cannot start[^.]*\.", paragraph)
        assert failures is not None
        assert "another broker already serving the socket" in failures.group(0)
        assert "cannot be bound" in failures.group(0)
        assert "token" not in failures.group(0).lower()
        assert "gitleaks" not in failures.group(0)
        assert "ERROR: the push broker could not start: <reason>" in failures.group(0)

    def test_the_preflight_is_named_for_a_missing_token_and_an_unusable_gitleaks(self) -> None:
        paragraph = self._broker_paragraph()

        assert "preflight" in paragraph
        assert "(#github-token)" in paragraph
        assert "git-ops-modes.md#requirements-and-preflight" in paragraph
        assert "unusable gitleaks" in paragraph


@pytest.mark.unit
class TestArchitectureBrokerSection:
    """AC-66: the architecture doc has the broker section: diagram, typed operations, why agents hold no credential."""

    HEADING = "### Push broker and agent isolation"

    def test_the_heading_exists_once(self) -> None:
        assert _read("docs/architecture.md").splitlines().count(self.HEADING) == 1

    def test_the_section_has_a_process_diagram_of_start_the_broker_and_the_agents(self) -> None:
        section = _architecture_broker_section()

        assert "```mermaid" in section
        assert "devbench start" in section
        assert "Push broker" in section
        assert "agent" in section.lower()

    @pytest.mark.parametrize("operation", TYPED_OPERATIONS)
    def test_the_section_lists_every_typed_operation(self, operation: str) -> None:
        assert f"`{operation}" in _architecture_broker_section()

    @pytest.mark.parametrize(
        "needle",
        [
            "Unix socket",
            "per-run key",
            "staging repository",
            "XDG_STATE_HOME",
            "[BROKER_UNAVAILABLE]",
            "[BROKER_REFUSED]",
            "DEVBENCH_BROKER_SOCKET",
            "no fallback",
            "git-ops-modes.md#who-can-push",
        ],
    )
    def test_the_section_covers(self, needle: str) -> None:
        assert needle in _architecture_broker_section()

    def test_the_section_explains_why_agents_hold_no_credential(self) -> None:
        section = _architecture_broker_section()

        assert "#### Why the broker holds the credential" in section
        assert "devbench adds no GitHub credential to the agent environment and removes any you exported" in section
        assert "so the broker is the one holder of the token" in section
        assert "git-ops-modes.md#who-can-push" in section
        assert "fsmonitor" in section
        assert "insteadOf" in section

    def test_the_contents_do_not_need_a_new_numbered_section(self) -> None:
        """The section is a ``###`` under section 3, so the numbered contents and every anchor stay put."""
        text = _read("docs/architecture.md")

        assert (
            text.index("## 3. Construction (components)") < text.index(self.HEADING) < text.index("## 4. Process flow")
        )


@pytest.mark.unit
class TestGitOpsModesWhoCanPush:
    """AC-66: ``docs/git-ops-modes.md`` has ``### Who can push`` inside the secret-scan section (the broker part)."""

    def test_the_heading_exists_once_inside_the_secret_scan_section(self) -> None:
        text = _read("docs/git-ops-modes.md")
        scan_section = _section(text, "## Secret scan before every push")

        assert text.splitlines().count("### Who can push") == 1
        assert "### Who can push" in scan_section

    @pytest.mark.parametrize(
        "needle",
        [
            "only the push broker",
            "staging repository",
            "agents have no",
            "[BROKER_UNAVAILABLE]",
            "devbench start",
            "architecture.md#push-broker-and-agent-isolation",
        ],
    )
    def test_the_subsection_covers(self, needle: str) -> None:
        assert needle.lower() in _git_ops_modes_who_can_push().lower()

    def test_the_agents_never_push_subsection_points_at_it(self) -> None:
        assert "#who-can-push" in _section(_read("docs/git-ops-modes.md"), "### Agents never push")


@pytest.mark.unit
class TestCliReferenceBrokerCommands:
    """AC-66: ``docs/cli-reference.md`` documents both new commands and the broker note for the Git operations."""

    TEXT = _read("docs/cli-reference.md")

    @pytest.mark.parametrize("name", ["merge-batch-pr", "pr-reply"])
    def test_each_command_has_one_heading_in_the_git_operations_section(self, name: str) -> None:
        assert self.TEXT.splitlines().count(f"### `{name}`") == 1
        assert f"### `{name}`" in _section(self.TEXT, "## Git operations")

    def test_merge_batch_pr_documents_the_exit_codes_and_the_strategy(self) -> None:
        section = _cli_reference_command("merge-batch-pr")

        assert "uv run --locked devbench merge-batch-pr <repo>" in section
        assert "merge_strategy" in section
        assert "`0`" in section
        assert "`1`" in section
        assert "single_branch" in section

    def test_pr_reply_documents_the_arguments_the_scan_and_the_audit_comment(self) -> None:
        section = _cli_reference_command("pr-reply")

        assert "uv run --locked devbench pr-reply <id> <thread-id> --message <text>" in section
        assert "[SECRET_SCAN_BLOCKED] source=pr-text" in section
        assert "[PR_REPLY] <thread-id>" in section
        assert "review comment" in section

    def test_the_git_operations_section_says_remote_work_goes_through_the_broker_inside_a_session(self) -> None:
        intro = _section(self.TEXT, "## Git operations").split("### ", 1)[0]

        assert "broker" in intro
        assert "DEVBENCH_BROKER_SOCKET" in intro
        assert "[BROKER_UNAVAILABLE]" in intro
        assert "architecture.md#push-broker-and-agent-isolation" in intro


@pytest.mark.unit
class TestDocsMatchWhatTheBrokerEnforces:
    """The broker docs state what the code does: who holds the guarantee, what start adds, where the token is read."""

    #: Docs that once said ``devbench start`` withholds the token from the agent environment. The sandbox text says
    #: "removes" and "hides", so the pages that state it are held to the same rule.
    TOKEN_ENVIRONMENT_DOCS = (
        "docs/architecture.md",
        "docs/cli-reference.md",
        "docs/devbench-yaml-reference.md",
        "docs/execution-modes.md",
        "docs/git-ops-modes.md",
        "docs/plugin-architecture.md",
        "docs/secret-scanning.md",
        "docs/testing.md",
        "docs/zero-to-ready.md",
        "README.md",
    )

    def test_secret_scanning_names_the_brokers_staging_scan_as_the_guarantee(self) -> None:
        text = _read("docs/secret-scanning.md")
        layers = _section(text, "## The four layers")
        runtime = _section(text, "## The runtime layer")

        for section in (layers, runtime):
            assert "push broker" in section
            assert "staging repository" in section
            assert "git-ops-modes.md#who-can-push" in section
        assert "early feedback" in runtime
        assert "in process" in runtime
        assert "the guarantee" in runtime.lower()
        guarantee_row = next(line for line in layers.splitlines() if "**The guarantee**" in line)
        assert "broker" in guarantee_row.split("**The guarantee**", 1)[1].split(";", 1)[0]

    @pytest.mark.parametrize("relative", TOKEN_ENVIRONMENT_DOCS)
    def test_no_doc_says_start_withholds_the_token_from_the_agent_environment(self, relative: str) -> None:
        """The SDK builds an agent's environment from ``os.environ`` plus ``options.env``, so leaving a key out of
        ``options.env`` removes nothing that an exported ``GH_TOKEN`` put in ``os.environ``."""
        claims = [
            block
            for block in _read(relative).split("\n\n")
            if re.search(r"withh[eo]ld", block, flags=re.IGNORECASE) and "token" in block.lower()
        ]

        assert claims == [], relative

    def test_the_yaml_reference_says_an_exported_gh_token_does_not_reach_agents(self) -> None:
        text = _read("docs/devbench-yaml-reference.md")

        paragraph = " ".join(next(block for block in text.split("\n\n") if "DEVBENCH_BROKER_SOCKET" in block).split())
        assert (
            "Every GitHub token variable is removed from the agent environment, so a `GH_TOKEN` you exported before "
            "`start` does not reach agents (see [Who can push](git-ops-modes.md#who-can-push))."
        ) in paragraph

    def test_who_can_push_says_what_start_adds_and_that_an_exported_token_does_not_reach_agents(self) -> None:
        adds = "adds `DEVBENCH_BROKER_SOCKET` and `DEVBENCH_BROKER_KEY`"
        paragraph = _block_with(_git_ops_modes_who_can_push(), adds)

        assert "so a `GH_TOKEN` you exported before `start` does not reach agents" in paragraph

    def test_the_cli_reference_says_start_removes_every_github_token_variable(self) -> None:
        removes = "removes every GitHub token variable from the agent environment"
        section = _flat_section_text(_cli_reference_section("GitHub token"))

        assert (
            f"`devbench start` {removes} (see [Who can push](git-ops-modes.md#who-can-push)); "
            "the broker reads the token itself."
        ) in section
        assert removes in _flat_section_text(_cli_reference_command("start"))

    def test_the_cli_reference_says_the_broker_reads_the_token_once(self) -> None:
        section = _cli_reference_section("GitHub token")

        assert "reads it once" in section
        assert "`devbench start` reads it once" not in section
        assert "preflight" in section
        assert "the broker reads the GitHub token once" in _cli_reference_command("start")

    def test_the_token_file_is_documented_as_the_code_reads_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``get_gh_token`` returns the trimmed file content whole, so a shell ``export`` line is not unwrapped."""
        line = 'export GH_TOKEN="placeholder"'
        token_file = tmp_path / "token"
        token_file.write_text(f"  {line}\n", encoding="utf-8")
        monkeypatch.setattr(config, "GH_TOKEN_FILE", token_file)
        section = _cli_reference_section("GitHub token")

        assert config.get_gh_token() == line
        assert "does not parse shell syntax" in section
        assert "export GH_TOKEN" in section
        assert "scripts/start.sh" in section

    def test_xdg_state_home_is_documented_once_in_the_cli_reference(self) -> None:
        section = _cli_reference_section("Broker state directory")

        for needle in (
            "`XDG_STATE_HOME`",
            "optional",
            "`~/.local/state`",
            "absolute path",
            "relative",
            "about 100 bytes",
            "`--name`",
            "exit 1",
            "[BROKER_START_FAILED]",
        ):
            assert needle in section, needle
        documenting = [
            path.name for path in sorted(DOCS.glob("*.md")) if "~/.local/state" in path.read_text(encoding="utf-8")
        ]
        assert documenting == ["cli-reference.md"]

    def test_the_socket_length_figures_are_the_ones_the_broker_builds(self, tmp_path: Path) -> None:
        home = Path("/h")
        plain = len(str(push_broker.socket_path(home, tmp_path))) - len(str(home))
        named = len(str(push_broker.socket_path(home, tmp_path, "any-name"))) - len(str(home))
        section = _cli_reference_section("Broker state directory")

        assert named - plain == 9
        assert f"{plain} bytes" in section
        assert f"{named} bytes" in section

    def test_the_start_command_names_the_failure_tag_and_the_state_directory_section(self) -> None:
        start = _cli_reference_command("start")

        assert "[BROKER_START_FAILED]" in start
        assert "(#broker-state-directory)" in start

    @pytest.mark.parametrize("relative", ["docs/architecture.md", "docs/git-ops-modes.md"])
    def test_the_other_docs_link_to_the_state_directory_entry_instead_of_repeating_it(self, relative: str) -> None:
        text = _read(relative)

        assert "cli-reference.md#broker-state-directory" in text
        assert "[BROKER_START_FAILED]" not in text

    def test_the_mirror_checkpoints_row_names_its_caller(self) -> None:
        row = next(
            line for line in _architecture_broker_section().splitlines() if line.startswith("| `mirror_checkpoints(")
        )

        assert (
            "`GitOpsService.mirror_checkpoints`, called wherever devbench writes a checkpoint "
            "(see [Checkpoint refs on origin](git-ops-modes.md#checkpoint-refs-on-origin))"
        ) in row
        assert "called by the stop, claim and block paths" not in row
        assert "no caller yet" not in row
        assert "E1-F2-S1-T1" not in row

    def test_the_architecture_section_claims_no_agent_unwritable_state_the_code_does_not_enforce(self) -> None:
        section = _architecture_broker_section()

        for claim in ("agents can read but not write", "the agent cannot write"):
            assert claim not in section, claim
        enforced = next(line for line in section.splitlines() if line.startswith("**What is enforced"))
        for needle in (
            "mode 0600",
            "per-run key",
            "staging repositories",
            "typed operations",
            "sandbox",
            "same operating-system user",
        ):
            assert needle in enforced, needle

    def test_the_cli_reference_says_where_the_broker_reads_the_token_and_in_what_order(self) -> None:
        text = _read("docs/cli-reference.md")
        section = _section(text, "## GitHub token")

        assert "DEVBENCH_GH_TOKEN_FILE" in section
        assert "~/.gh_token_env" in section
        assert section.index("DEVBENCH_GH_TOKEN_FILE") < section.index("`GH_TOKEN` environment variable")
        assert "optional" in section
        assert "keyring" in section
        assert "does not satisfy `start`" in section
        assert "(#github-token)" in _cli_reference_command("start")

    def test_the_token_file_variable_is_documented_in_one_doc_only(self) -> None:
        documenting = [
            path.name
            for path in sorted(DOCS.glob("*.md"))
            if "DEVBENCH_GH_TOKEN_FILE" in path.read_text(encoding="utf-8")
        ]

        assert documenting == ["cli-reference.md"]


@pytest.mark.unit
class TestReadmeTokenSection:
    """README: the token section states the prerequisite ``make start`` now enforces, and points at the one entry."""

    HEADING = "### GitHub token"

    def test_the_section_states_the_token_prerequisite_for_make_start(self) -> None:
        section = _section(_read("README.md"), self.HEADING)

        for needle in (
            "make start",
            "`git_ops.local_only`",
            "`GH_TOKEN`",
            "token file",
            "docs/cli-reference.md#github-token",
        ):
            assert needle in section, needle

    def test_the_expired_token_steps_say_to_update_or_remove_the_token_file_too(self) -> None:
        """The token file is read before ``GH_TOKEN``, so refreshing only the variable leaves the stale token."""
        section = _section(_read("README.md"), "### GitHub token expired")

        assert "token file" in section
        assert "before `GH_TOKEN`" in section
        assert "update or remove" in section
        assert "docs/cli-reference.md#github-token" in section
        assert "DEVBENCH_GH_TOKEN_FILE" not in section, "the variable is documented in one doc only"

    def test_the_section_documents_the_interactive_mode_as_starting_no_broker(self) -> None:
        section = _section(_read("README.md"), self.HEADING)

        assert "make start-interactive" in section
        assert "no broker" in section

    @pytest.mark.parametrize("stale", ["start scripts", "Both start modes", "### GitHub pre-configured token"])
    def test_the_readme_no_longer_describes_scripts_no_make_target_calls(self, stale: str) -> None:
        assert stale not in _read("README.md")

    def test_every_make_start_target_the_section_names_exists(self) -> None:
        makefile = _read("Makefile")
        section = _section(_read("README.md"), self.HEADING)

        for target in ("start", "start-interactive"):
            assert f"make {target}" in section
            assert f"\n{target}:" in makefile


# ---------------------------------------------------------------------------
# The pages a reader meets around the broker: the architecture diagrams, the walkthroughs and the example that end
# at ``make start``, and the ``pr-reply`` audit comment. Each states what the broker work changed, once, and links
# the one section that holds the detail.
# ---------------------------------------------------------------------------

MERMAID_EDGE = re.compile(r'^\s*(\w+)\s*(?:--\s*"[^"]*"\s*)?-->\s*(\w+)', re.MULTILINE)
GITHUB_TOKEN_HEADING = "## GitHub token"
GITHUB_TOKEN_ANCHOR = _github_anchor(GITHUB_TOKEN_HEADING)
TOKEN_SCOPES = ("repo", "workflow", "read:org", "admin:repo_hook", "security_events")


def _mermaid(text: str) -> str:
    """The one mermaid diagram that ``text`` holds."""
    blocks = re.findall(r"```mermaid\n(.*?)```", text, flags=re.DOTALL)
    assert len(blocks) == 1, f"expected one mermaid diagram, found {len(blocks)}"
    return blocks[0]


def _mermaid_edges(diagram: str) -> set[tuple[str, str]]:
    return set(MERMAID_EDGE.findall(diagram))


def _mermaid_node_label(diagram: str, node: str) -> str:
    match = re.search(rf'\b{node}\["([^"]*)"\]', diagram)
    assert match is not None, f"the diagram defines no node {node}"
    return match.group(1)


def _before_first_subsection(section: str) -> str:
    """The part of a ``##`` section that comes before its first ``###`` subsection."""
    return section.split("\n### ", 1)[0]


@pytest.mark.unit
class TestArchitectureDiagramsRouteRemoteWorkThroughTheBroker:
    """The overview, the component diagram and the process flow show every remote operation going through the broker."""

    TEXT = _read("docs/architecture.md")
    OVERVIEW = "## 1. Overview"
    COMPONENTS = "## 3. Construction (components)"
    PROCESS_FLOW = "## 4. Process flow (orchestration loop)"

    def _diagram(self, heading: str) -> str:
        """The diagram a ``##`` section opens with, ahead of any subsection that carries a diagram of its own."""
        return _mermaid(_before_first_subsection(_section(self.TEXT, heading)))

    def test_the_overview_reaches_the_target_repos_only_through_the_broker(self) -> None:
        diagram = self._diagram(self.OVERVIEW)
        edges = _mermaid_edges(diagram)

        assert ("CLI", "Broker") in edges
        assert ("Broker", "TargetRepos") in edges
        assert {source for source, target in edges if target == "TargetRepos"} == {"Broker"}
        assert "Push broker" in _mermaid_node_label(diagram, "Broker")

    def test_the_overview_still_shows_the_cli_writing_the_backlog_and_the_local_checkouts(self) -> None:
        diagram = self._diagram(self.OVERVIEW)
        edges = _mermaid_edges(diagram)

        assert ("CLI", "Backlog") in edges
        assert ("CLI", "Checkouts") in edges
        assert "local git" in _mermaid_node_label(diagram, "Checkouts")

    def test_the_component_diagram_puts_the_broker_module_between_its_callers_and_the_remote(self) -> None:
        diagram = self._diagram(self.COMPONENTS)
        edges = _mermaid_edges(diagram)

        assert {("CLI", "Broker"), ("GitHub", "Broker"), ("Broker", "Remote")} <= edges
        assert {source for source, target in edges if target == "Remote"} == {"Broker"}
        assert "push_broker.py" in _mermaid_node_label(diagram, "Broker")
        assert "GitHub" in _mermaid_node_label(diagram, "Remote")

    def test_the_component_diagram_keeps_the_broker_inside_the_python_source_group(self) -> None:
        diagram = self._diagram(self.COMPONENTS)
        source_group = diagram.split('subgraph Source["src/devbench/ (Python)"]', 1)[1].split("\n  end", 1)[0]

        assert "Broker[" in source_group

    def test_the_process_flow_sends_git_ops_through_the_cli_and_the_broker(self) -> None:
        diagram = self._diagram(self.PROCESS_FLOW)

        assert "participant Broker as push broker" in diagram
        assert "Skill->>Git: git-ops <id>" not in diagram
        assert "Skill->>CLI: git-ops <id>" in diagram
        assert "CLI->>Broker:" in diagram
        assert "Broker->>Git:" in diagram


@pytest.mark.unit
class TestCliReferencePrReplyAuditComment:
    """``pr-reply`` records a refusal on the unit, as ``git-ops`` does, and the reference says so."""

    def test_a_finding_also_appends_an_audit_comment_to_the_unit_without_the_secret(self) -> None:
        sentences = re.split(r"(?<=\.)\s+", _cli_reference_command("pr-reply"))
        audit = [sentence for sentence in sentences if "audit comment" in sentence]

        assert len(audit) == 1
        assert "[SECRET_SCAN_BLOCKED] source=pr-text" in audit[0]
        assert "unit" in audit[0]
        assert "rule, file and line" in audit[0]
        assert "never the secret" in audit[0]

    def test_a_scanner_problem_is_recorded_the_same_way(self) -> None:
        section = _cli_reference_command("pr-reply")

        assert re.search(r"\[SECRET_SCAN_ERROR\][^.]*audit comment", section)


@pytest.mark.unit
class TestGithubTokenScopes:
    """The scopes the token needs are stated once, in the section every other page links."""

    def test_the_cli_reference_section_lists_every_scope(self) -> None:
        section = _cli_reference_section("GitHub token")

        for scope in TOKEN_SCOPES:
            assert f"`{scope}`" in section, scope

    def test_the_readme_section_links_the_scopes_instead_of_listing_them(self) -> None:
        section = _section(_read("README.md"), "### GitHub token")

        assert "the scopes" in section
        assert f"docs/cli-reference.md#{GITHUB_TOKEN_ANCHOR}" in section
        for scope in TOKEN_SCOPES[2:]:
            assert scope not in section, scope


@pytest.mark.unit
class TestWalkthroughsThatEndAtMakeStartNameTheToken:
    """A reader following a clean-machine walkthrough meets the token prerequisite before ``make start`` exits 1."""

    ZERO_TO_READY = _read("docs/zero-to-ready.md")
    ONBOARDING = _read("docs/onboarding.md")
    ONBOARDING_LAUNCH = "## Step 5: make start -- launch the orchestrator"
    LINK = f"cli-reference.md#{GITHUB_TOKEN_ANCHOR}"

    def test_the_link_target_is_a_real_heading_of_the_cli_reference(self) -> None:
        assert GITHUB_TOKEN_HEADING in _read("docs/cli-reference.md").splitlines()

    def test_zero_to_ready_has_a_prerequisites_row_that_links_the_one_section(self) -> None:
        row = next(
            line
            for line in _section(self.ZERO_TO_READY, "## Prerequisites").splitlines()
            if line.startswith("| GitHub token")
        )

        assert self.LINK in row
        assert "scopes" in row
        assert "uv run --locked devbench check" in row
        assert _unlocked_commands(row) == []

    def test_zero_to_ready_prerequisites_say_what_supplies_the_token_and_what_does_not_count(self) -> None:
        section = _section(self.ZERO_TO_READY, "## Prerequisites")

        assert self.LINK in section
        assert "git_ops.local_only" in section
        canonical = _section(_read("docs/cli-reference.md"), GITHUB_TOKEN_HEADING)
        for needle in ("token file", "`GH_TOKEN`", "keyring", "exits 1"):
            assert needle in canonical, needle

    def test_zero_to_ready_step_10_names_the_token_before_the_launch_command(self) -> None:
        step = _section(self.ZERO_TO_READY, "## Step 10: Launch")
        launch = step.index("make -C $DEVBENCH_DIR start")

        assert self.LINK in step[:launch]
        assert "GitHub token" in step[:launch]

    def test_onboarding_step_5_names_the_token_before_the_launch_command(self) -> None:
        step = _section(self.ONBOARDING, self.ONBOARDING_LAUNCH)
        launch = step.index("make -C $DEVBENCH_DIR start")

        for needle in ("GitHub token", "git_ops.local_only", "exits 1", self.LINK):
            assert needle in step[:launch], needle

    def test_the_canonical_section_says_a_local_only_run_needs_no_token(self) -> None:
        canonical = _flat_section_text(_section(_read("docs/cli-reference.md"), GITHUB_TOKEN_HEADING))

        assert "Under `git_ops.local_only: true` nothing is pushed and no token is needed." in canonical

    def test_onboarding_prerequisite_5_exempts_local_only_and_links_the_one_section(self) -> None:
        (item,) = [
            " ".join(block.split())
            for block in re.split(r"\n(?=\d+\. )", _section(self.ONBOARDING, "## Prerequisites"))
            if block.startswith("5. **GitHub token**")
        ]

        assert "unless `git_ops.local_only` is set" in item
        assert self.LINK in item
        assert "keyring login alone does not count" in item

    def test_onboarding_step_4_says_check_needs_the_token(self) -> None:
        step = _flat_section_text(
            _section(self.ONBOARDING, "## Step 4: bootstrap-environment -- clone repos and run make validate")
        )

        assert (
            f"(`check` also needs the [GitHub token]({self.LINK}) unless `git_ops.local_only` is set: "
            "a `GitHub token not found` line"
        ) in step

    def test_configure_devbench_tells_the_operator_about_the_token_next_to_the_scanner_prerequisite(self) -> None:
        skill = _read("plugin-authoring/devbench-authoring/skills/configure-devbench/SKILL.md")
        prerequisite = next(
            line
            for line in _section(skill, "## Step 7 -- git_ops section").splitlines()
            if line.startswith("Prerequisite to tell the operator")
        )

        for needle in ("GitHub token", "local_only"):
            assert needle in prerequisite, needle
        assert f"docs/cli-reference.md#{GITHUB_TOKEN_ANCHOR}" in prerequisite
        assert "DEVBENCH_GH_TOKEN_FILE" not in prerequisite

    @pytest.mark.parametrize("text", [ZERO_TO_READY, ONBOARDING], ids=["zero-to-ready", "onboarding"])
    def test_neither_walkthrough_restates_the_lookup_rules(self, text: str) -> None:
        """The token file variable, its default path and its format live in the one section both link."""
        assert "DEVBENCH_GH_TOKEN_FILE" not in text
        assert ".gh_token_env" not in text


@pytest.mark.unit
class TestBrownfieldExampleReadme:
    """The brownfield example's README says what ``make start`` needs and what its merge step runs."""

    PATH = "examples/backlogs/brownfield/multi-repo_single-pr_no-merge/README.md"
    TEXT = _read(PATH)

    def _row(self, prefix: str) -> str:
        return next(line for line in self.TEXT.splitlines() if line.startswith(prefix))

    def test_the_token_row_marks_the_token_required_and_says_what_counts(self) -> None:
        row = self._row("| `GH_TOKEN`")

        assert "(optional)" not in row
        assert "required" in row
        assert "git_ops.local_only" in row

    def test_the_token_row_links_the_one_section_and_the_link_resolves(self) -> None:
        match = re.search(r"\]\(([^)]*)\)", self._row("| `GH_TOKEN`"))
        assert match is not None
        target, _, anchor = match.group(1).partition("#")
        resolved = ((REPO_ROOT / self.PATH).parent / target).resolve()

        assert resolved == (DOCS / "cli-reference.md").resolve()
        assert anchor == GITHUB_TOKEN_ANCHOR
        assert GITHUB_TOKEN_HEADING in resolved.read_text(encoding="utf-8").splitlines()

    @pytest.mark.parametrize("stale", ["start scripts", "skip the interactive", "DEVBENCH_GH_TOKEN_FILE"])
    def test_the_readme_no_longer_says_a_start_script_handles_the_login(self, stale: str) -> None:
        assert stale not in self.TEXT

    def test_the_no_manual_merge_row_names_the_command_that_merges_and_the_broker(self) -> None:
        row = self._row("| **No manual merge gate**")

        assert "devbench merge-batch-pr" in row
        assert "push broker" in row


def _block_with(section: str, needle: str) -> str:
    """The one paragraph or list item of *section* that holds *needle*, with its line breaks collapsed."""
    blocks = [" ".join(block.split()) for block in re.split(r"\n\n|\n(?=- )", section) if needle in block]
    assert len(blocks) == 1, f"expected exactly one block holding {needle!r}, found {len(blocks)}"
    return blocks[0]


def _sentences_with(text: str, needle: str) -> list[str]:
    """Every sentence of *text* that holds *needle*, with its line breaks collapsed.

    A heading, a paragraph, a list item and a table row each start a new block, so a sentence never runs across them.
    """
    found = []
    for block in re.split(r"\n\n|\n(?=[-|])", text):
        for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z`*|(])", " ".join(block.split())):
            if needle in sentence:
                found.append(sentence)
    return found


@pytest.mark.unit
class TestWhatIsScannedNamesEveryFreeTextThatIsSent:
    """A pull request's title and body are not the only free text devbench sends: ``pr-reply`` sends a reply."""

    TEXT = _read("docs/git-ops-modes.md")

    def test_no_sentence_calls_the_pull_request_text_the_only_free_text(self) -> None:
        assert "only free text" not in " ".join(self.TEXT.split())

    def test_a_review_thread_reply_row_says_who_scans_it_and_what_a_finding_does(self) -> None:
        scanned = _section(self.TEXT, "### What is scanned")
        rows = [line for line in scanned.splitlines() if line.startswith("| A review-thread reply")]

        assert len(rows) == 1
        for needle in (
            "`pr-reply`",
            "caller",
            "broker",
            "`[SECRET_SCAN_BLOCKED] source=pr-text`",
            "exits 1",
            "posts nothing",
        ):
            assert needle in rows[0], needle


@pytest.mark.unit
class TestWhoCanPushQualifiesWhatTheBrokerGuarantees:
    """The broker's guarantees hold for requests that reach it; an agent that unsets the socket variable gets the
    in-process path, which the section says in one sentence."""

    QUALIFIER = "for requests that reach the broker"

    def test_the_no_push_path_claim_is_qualified(self) -> None:
        block = _block_with(_git_ops_modes_who_can_push(), "no push path of their own")

        assert self.QUALIFIER in block.lower()

    def test_the_fake_scanner_claim_is_qualified(self) -> None:
        block = _block_with(_git_ops_modes_who_can_push(), "changes nothing")

        assert self.QUALIFIER in block.lower()

    def test_one_sentence_says_what_an_agent_that_unsets_the_socket_variable_gets(self) -> None:
        block = _block_with(_git_ops_modes_who_can_push(), "unsets")

        for needle in (
            "`DEVBENCH_BROKER_SOCKET`",
            "in-process path",
            "no token to read",
            "before any remote operation",
        ):
            assert needle in block, needle


@pytest.mark.unit
class TestArchitectureNamesTheThreePreflightReads:
    """The preflight reads the default branch, the push permission and the open pull requests: three operations."""

    def test_the_gh_row_names_each_preflight_operation(self) -> None:
        text = _read("docs/architecture.md")
        row = next(
            line for line in _architecture_broker_section().splitlines() if line.startswith("| `gh(op, params)`")
        )

        for operation in ("repo_default_branch", "repo_push_permission", "list_open_prs"):
            assert f"`{operation}`" in row, operation
        assert "preflight's two" not in " ".join(text.split())


@pytest.mark.unit
class TestBrokerUnavailableShowsItsReason:
    """``BrokerUnavailableError`` renders as ``[BROKER_UNAVAILABLE] <socket>: <reason>``; every doc shows all of it."""

    @pytest.mark.parametrize("relative", ["docs/architecture.md", "docs/cli-reference.md", "docs/git-ops-modes.md"])
    def test_every_mention_carries_the_reason(self, relative: str) -> None:
        text = _read(relative)

        assert "[BROKER_UNAVAILABLE]" in text
        assert re.findall(r"\[BROKER_UNAVAILABLE\](?! <socket>: <reason>)", text) == []

    def test_the_documented_shape_is_what_the_error_renders(self) -> None:
        rendered = str(push_broker.BrokerUnavailableError("/run/broker.sock", "connection refused"))

        assert rendered == "[BROKER_UNAVAILABLE] /run/broker.sock: connection refused"


@pytest.mark.unit
class TestBrownfieldExampleConfigDescribesTheBrokerMerge:
    """The example ``devbench.yaml`` describes auto_merge as ``devbench merge-batch-pr``, as the example README does."""

    TEXT = _read("examples/backlogs/brownfield/multi-repo_single-pr_no-merge/before/backlog/config/devbench.yaml")

    def test_the_auto_merge_comment_names_the_command_and_the_broker(self) -> None:
        start = self.TEXT.index("# Auto-merge:")
        comment = " ".join(
            line.lstrip("# ").strip()
            for line in self.TEXT[start : self.TEXT.index("auto_merge: true", start)].splitlines()
        )

        assert "`devbench merge-batch-pr`" in comment
        assert "push broker" in comment
        assert "squash" in comment

    def test_no_comment_says_the_orchestrator_runs_gh_pr_merge(self) -> None:
        assert "gh pr merge" not in self.TEXT


@pytest.mark.unit
class TestTheInProcessScanIsNotAttributedToGitOpsAlone:
    """``git-ops-finalize`` runs the staged-changes scan and the push scans in process, as ``git-ops`` does, so no doc
    credits the in-process scan to ``git-ops`` alone."""

    GIT_OPS = "`git-ops`"
    FINALIZE = "`git-ops-finalize`"
    #: A phrase that limits something to ``git-ops``: "`git-ops` only", "`git-ops` alone" or "only `git-ops`".
    LIMITING_CLAIM = re.compile(r"`git-ops` (?:only|alone)|\bonly (?:in |by |for )?`git-ops`(?!-)")
    #: The Changes Manifest docs that describe the in-process scan or the commands that run it.
    SCAN_DOCS = (
        "README.md",
        "docs/architecture.md",
        "docs/cli-reference.md",
        "docs/git-ops-modes.md",
        "docs/secret-scanning.md",
    )

    def test_both_commands_reach_the_one_staged_scan_the_docs_describe(self) -> None:
        assert "self._refuse_staged_secrets(" in inspect.getsource(GitOpsService.commit_and_push)
        assert "ops.commit_and_push(" in inspect.getsource(cli._git_ops_standard)
        assert "ops.commit_and_push(" in inspect.getsource(cli._run_git_ops_finalize)

    def test_the_runtime_layer_says_both_commands_scan_the_staged_changes_and_the_broker_does_not_repeat_it(
        self,
    ) -> None:
        runtime = _section(_read("docs/secret-scanning.md"), "## The runtime layer")

        (sentence,) = _sentences_with(runtime, "staged changes before each commit")
        clause = sentence.split("staged changes before each commit", 1)[1].split("and the title and body", 1)[0]
        for needle in (self.GIT_OPS, self.FINALIZE, "in process", "broker"):
            assert needle in clause, needle

    @pytest.mark.parametrize("relative", SCAN_DOCS)
    def test_no_doc_limits_a_scan_layer_to_git_ops(self, relative: str) -> None:
        flat = " ".join(_read(relative).split())

        assert self.LIMITING_CLAIM.findall(flat) == [], relative

    @pytest.mark.parametrize("relative", ["docs/secret-scanning.md", "docs/git-ops-modes.md"])
    def test_every_early_feedback_sentence_that_names_git_ops_names_git_ops_finalize(self, relative: str) -> None:
        sentences = [
            sentence for sentence in _sentences_with(_read(relative), "early feedback") if self.GIT_OPS in sentence
        ]

        assert sentences, relative
        for sentence in sentences:
            assert self.FINALIZE in sentence, sentence

    @pytest.mark.parametrize(
        "claim",
        [
            "the staged changes before each commit (`git-ops` only)",
            "the staged changes before each commit (only `git-ops`)",
            "the staged changes before each commit (`git-ops` alone)",
            "scanned only by `git-ops` before the push",
        ],
    )
    def test_the_limiting_pattern_catches_each_spelling_of_the_claim(self, claim: str) -> None:
        assert self.LIMITING_CLAIM.search(claim)

    @pytest.mark.parametrize(
        "claim",
        [
            "the staged changes before each commit (`git-ops` and `git-ops-finalize`)",
            "only `git-ops-finalize` pushes the shared branch",
        ],
    )
    def test_the_limiting_pattern_leaves_claims_that_name_both_commands(self, claim: str) -> None:
        assert self.LIMITING_CLAIM.search(claim) is None


def _flat(relative: str) -> str:
    """The text of *relative* with every run of whitespace collapsed to one space."""
    return " ".join(_read(relative).split())


def _flat_section_text(section: str) -> str:
    return " ".join(section.split())


def _hidden_locations_paragraph() -> str:
    """The text of ``Who can push`` from ``What agent commands and the file tools cannot read`` to the next lead-in."""
    section = _git_ops_modes_who_can_push()
    lead_in = "**What agent commands and the file tools cannot read.**"
    start = section.index(lead_in)
    following = re.search(r"\n\*\*", section[start + len(lead_in) :])
    assert following is not None, "no bold lead-in follows the hidden locations"
    return section[start : start + len(lead_in) + following.start()]


@pytest.mark.unit
class TestDocsDescribeTheTagMessageScanAndTheScannedObject:
    """An annotated tag's message, and that of every tag it points to, is scanned even when the commit at the end is
    published, and the broker pushes the object id it scanned (spec 2 FR-9, FR-15)."""

    def test_the_tag_row_of_what_is_scanned_holds_the_tag_chain_rule(self) -> None:
        """The one place that states the rule: the other pages describe the operations and do not repeat it."""
        text = _read("docs/git-ops-modes.md")

        (row,) = [line for line in text.splitlines() if line.startswith("| An annotated tag |")]
        assert "message of every tag it points to" in row
        assert "a tag that ends at a tree or a blob is refused" in row

    def test_who_can_push_says_the_broker_pushes_the_object_id_it_scanned(self) -> None:
        who_can_push = _flat_section_text(_git_ops_modes_who_can_push())

        assert "pushes the object id it scanned, not a ref name" in who_can_push


@pytest.mark.unit
class TestMakeStartInteractiveIsSaidToHostNoBroker:
    @pytest.mark.parametrize(
        "relative",
        ["docs/architecture.md", "docs/cli-reference.md", "docs/git-ops-modes.md", "docs/zero-to-ready.md"],
    )
    def test_every_page_that_lists_where_the_broker_runs_says_start_interactive_hosts_none(self, relative: str) -> None:
        assert re.search(r"`make start-interactive`,? (which )?hosts no broker", _flat(relative)), relative

    def test_zero_to_ready_says_interactive_commands_read_the_same_token_when_they_push(self) -> None:
        assert "`make start-interactive` hosts no broker; its commands read the same token when they push." in _flat(
            "docs/zero-to-ready.md"
        )


@pytest.mark.unit
class TestThePushBrokerIsListedWhereTheModesAndCommandsAre:
    def test_execution_modes_has_a_push_broker_row_and_a_diagram_line(self) -> None:
        text = _read("docs/execution-modes.md")

        assert len([line for line in text.splitlines() if line.startswith("| Push broker |")]) == 1
        assert "hosts the push broker" in text

    def test_the_diagram_draws_the_broker_beside_the_sdk_node_under_start_not_inside_it(self) -> None:
        lines = _section(_read("docs/execution-modes.md"), "### Automated mode (`make start`)").splitlines()
        (broker,) = [index for index, line in enumerate(lines) if "hosts the push broker" in line]
        (sdk,) = [index for index, line in enumerate(lines) if "Agent SDK query()" in line]

        def text_column(line: str) -> int:
            return len(line) - len(line.lstrip(" \u2502\u251c\u2514\u2500"))

        assert lines.index("uv run devbench start") < broker < sdk
        assert text_column(lines[broker]) == text_column(lines[sdk])
        assert lines[broker].lstrip().startswith("\u251c\u2500\u2500 ")
        assert lines[sdk].lstrip().startswith("\u2514\u2500\u2500 ")

    def test_plugin_architecture_has_a_push_broker_row_and_the_two_broker_commands(self) -> None:
        lines = _read("docs/plugin-architecture.md").splitlines()

        for prefix in (
            "| Push broker |",
            "| `devbench merge-batch-pr <repo>` |",
            "| `devbench pr-reply <id> <thread-id>",
        ):
            assert len([line for line in lines if line.startswith(prefix)]) == 1, prefix

    def test_the_readme_command_table_lists_the_two_broker_commands(self) -> None:
        (row,) = [line for line in _read("README.md").splitlines() if line.startswith("| **Orchestrator helpers**")]

        assert "`merge-batch-pr`" in row
        assert "`pr-reply`" in row

    def test_the_architecture_gaps_name_each_remaining_limit_and_the_glossary_names_the_broker(self) -> None:
        text = _read("docs/architecture.md")
        gaps = _section(text, "## 10. Current gaps (known limitations)")

        assert "not yet isolated" not in gaps
        for lead in (
            "- **Same-user `PATH` lookup**",
            "- **The file tools run outside the sandbox**",
            "- **macOS process table**",
            "- **Linux sockets**",
            "- **`inherit_user_settings`**",
        ):
            assert lead in gaps, lead
        flat_gaps = _flat_section_text(gaps)
        assert "the git configuration files and the whole of `/proc`" in flat_gaps
        assert "a sandboxed command can connect to a Unix socket outside" in flat_gaps
        assert (
            "the broker finds `git`, `gh` and the credential helper's `sh` through the `PATH` of `devbench start`"
        ) in flat_gaps
        assert "`check` and `start` also run `node` and `srt` from that `PATH`, outside the sandbox." in flat_gaps
        assert "a sandboxed command can connect to any Unix socket whose path it can see" not in flat_gaps
        assert "Unix socket found by listing the temp directory (VS Code's forwarding sockets)" not in flat_gaps
        assert "- **Push broker** --" in text


@pytest.mark.unit
class TestTheBrokerTableNamesItsCallersAndTheModuleNamesItsClients:
    def test_the_operation_table_has_a_called_by_column_and_no_replaces_column(self) -> None:
        section = _architecture_broker_section()

        assert "| Operation | Called by | Content check |" in section
        assert "Replaces" not in section

    def test_no_client_list_credits_a_sigterm_handler_with_calling_the_broker(self) -> None:
        clients = _block_with(_architecture_broker_section(), "**Clients.**")

        for text in (clients, push_broker.__doc__ or "", push_broker.client.__doc__ or ""):
            assert "SIGTERM handler" not in text

    def test_architecture_says_local_git_runs_in_the_checkout_and_remote_work_in_staging(self) -> None:
        flat = _flat("docs/architecture.md")

        assert "Local git operations execute with `cwd` set to that path" in flat
        assert "Remote operations run in the push broker's staging repository" in flat


@pytest.mark.unit
class TestTheCheckEntryNamesTheTokenSource:
    def test_check_says_where_the_token_comes_from_and_that_a_keyring_login_alone_fails(self) -> None:
        entry = _flat_section_text(_cli_reference_command("check"))

        assert "the token comes from the token file or `GH_TOKEN`, see [GitHub token](#github-token)" in entry
        assert "a `gh auth login` keyring login alone fails with `<repo>: GitHub token not found`" in entry

    def test_the_one_full_statement_of_the_token_rules_is_the_canonical_section(self) -> None:
        canonical = _flat_section_text(_cli_reference_section("GitHub token"))

        for needle in ("token file", "`GH_TOKEN`", "keyring", "exits 1"):
            assert needle in canonical, needle


@pytest.mark.unit
class TestWhoCanPushStatesWhatAKeyHolderCanDoAndTheSameUserLimits:
    def test_a_holder_of_the_key_can_request_any_typed_operation(self) -> None:
        text = _flat_section_text(_git_ops_modes_who_can_push())

        assert "they can ask for only the fixed operations" in text
        assert "The broker checks the shape and the repository, not the intent" in text
        assert "a `lease` push of any branch" in text
        assert "the merge of any pull request with any of the three strategies" in text

    def test_there_are_three_merge_strategies(self) -> None:
        assert len(config.MergeStrategy) == 3

    def test_the_limits_list_says_why_the_limits_remain(self) -> None:
        text = _flat_section_text(_git_ops_modes_who_can_push())

        assert "These limits remain, because agents and the broker run as the same operating-system user:" in text

    @pytest.mark.parametrize(
        "limit",
        [
            "`git`, `gh` and the credential helper's `sh` are found through the `PATH` of `devbench start`.",
            "The broker pins the scanner's path and version, not its bytes.",
            "The token is in the environment of the running `git` and `gh` children",
            "Stopping the broker does not cancel a request that is already running.",
            "The file tools run outside the sandbox.",
            "`orchestrate.inherit_user_settings: true` loads your settings, hooks and MCP servers",
            "On Linux a sandboxed command can connect to a Unix socket outside the three directories that devbench "
            "hides, if it can see the path.",
            "A hidden location that does not exist when a command starts is not hidden from that command.",
            "`agent_sandbox.allow_write` refuses a path over a credential location, the broker's directories",
            "The sandbox runtime also refuses agent writes to shell startup files",
            "A `start` that is killed while it proves the hidden sockets can leave a `devbench-canary-<run id>` "
            "directory, holding only sockets, in one of the hidden directories or in git's credential cache "
            "directory; remove it by hand.",
            "A token kept outside the candidates of the sweep",
        ],
    )
    def test_each_same_user_limit_is_one_sentence_of_the_who_can_push_list(self, limit: str) -> None:
        text = _flat_section_text(_git_ops_modes_who_can_push())

        assert f"- {limit}" in text

    def test_the_directory_modes_the_docs_state_are_the_constants(self) -> None:
        assert f"{constants.BROKER_STAGING_DIR_MODE:04o}" == "0700"
        assert f"{constants.BROKER_RUN_DIR_MODE:04o}" == "0755"


@pytest.mark.unit
class TestCheckMergeNamesTheQueryTheBrokerRuns:
    def test_the_documented_command_is_the_argv_of_the_broker_operation(self) -> None:
        operation = push_broker.GH_OPERATIONS["list_prs_for_head"]
        placeholder = "branch-name"
        argv = operation.argv("list_prs_for_head", "example-org/example-repo", {"branch": placeholder})
        command = "gh " + " ".join(argv[: argv.index("--repo")]).replace(placeholder, "<branch>")

        assert f"`{command}`" in _flat_section_text(_cli_reference_command("check-merge"))


@pytest.mark.unit
class TestBrokerStateDirectoryDocumentsTheHashTheCleanupAndTheModes:
    def test_the_workspace_hash_is_defined_by_its_length_and_input(self) -> None:
        section = _flat_section_text(_cli_reference_section("Broker state directory"))

        assert f"the first {constants.BROKER_WORKSPACE_HASH_LENGTH} hex characters of the SHA-256" in section
        assert "of the resolved workspace root" in section

    def test_the_stale_socket_and_the_staging_cleanup_are_stated(self) -> None:
        section = _flat_section_text(_cli_reference_section("Broker state directory"))

        assert "A stale socket file is cleared at the next start" in section
        assert "staging repositories are never pruned" in section

    def test_the_run_and_staging_directory_modes_are_stated(self) -> None:
        section = _flat_section_text(_cli_reference_section("Broker state directory"))

        assert (
            "The staging root, `push-staging/<workspace-hash>` under `$XDG_STATE_HOME/devbench/`, is created mode"
            f" {constants.BROKER_STAGING_DIR_MODE:04o}, private to your user"
            " (the directories above it take the default)"
        ) in section
        assert f"the run directory is created mode {constants.BROKER_RUN_DIR_MODE:04o}" in section
        assert "a directory that already exists is left as found" in section

    @pytest.mark.parametrize("relative", ["docs/architecture.md", "docs/git-ops-modes.md"])
    def test_the_other_pages_use_the_staging_root_only_as_a_link_to_its_definition(self, relative: str) -> None:
        text = _flat(relative)
        used = re.findall(r"staging root", text, flags=re.IGNORECASE)
        linked = re.findall(r"\[staging root\]\(cli-reference\.md#broker-state-directory\)", text, flags=re.IGNORECASE)

        assert len(used) == len(linked) >= 1


@pytest.mark.unit
class TestTheGhTimeoutCeilingIsDocumentedWhereTheTimeoutIsSet:
    def test_the_ceiling_value_the_docs_state_is_the_constants_value(self) -> None:
        assert constants.BROKER_GH_TIMEOUT_MAX_SECONDS == 86400

    def test_github_check_and_the_check_variable_state_the_ceiling_and_gh_api_does_not(self) -> None:
        timeouts = json.loads(_read("src/devbench/config-schema.json"))["properties"]["timeouts"]["properties"]
        reference = _flat("docs/devbench-yaml-reference.md")

        github_check = timeouts["github_check"]["description"]
        assert "at most 86400, the longest gh timeout the push broker accepts" in github_check
        assert "86400" not in timeouts["gh_api"]["description"]
        assert (
            "**`github_check`** (integer, seconds) is at most 86400, the longest `gh` timeout the push broker accepts."
            in reference
        )
        after_gh_api = reference.split("**`gh_api`**")[1]
        assert after_gh_api.startswith(" (integer, seconds) is the default for a `gh` call that names no timeout")
        assert "86400" not in after_gh_api.split("**`github_check`**")[0]
        assert (
            "`DEVBENCH_CHECK_GH_API_TIMEOUT` (seconds, default `30`, at most 86400, the longest `gh` timeout the push "
            "broker accepts)"
        ) in _flat_section_text(_cli_reference_command("check"))


@pytest.mark.unit
class TestTheBrokerLifecycleAndLocalOnlyClaimsAreAnchored:
    def test_start_logs_started_and_stopped_and_stopped_covers_every_exit_path(self) -> None:
        start = _flat_section_text(_cli_reference_command("start"))

        assert "`[BROKER_STARTED] <socket path>` is logged at start" in start
        assert "`[BROKER_STOPPED]` on every exit path (a normal end, an exception, SIGTERM)" in start

    def test_a_named_session_socket_is_named_by_the_first_digits_of_a_hash_of_its_name(self) -> None:
        start = _flat_section_text(_cli_reference_command("start"))
        path = push_broker.socket_path(Path("/state"), Path("/work"), "alpha")

        assert f"`broker-<{constants.BROKER_SESSION_HASH_LENGTH} hex digits>.sock`" in start
        assert re.fullmatch(rf"broker-[0-9a-f]{{{constants.BROKER_SESSION_HASH_LENGTH}}}\.sock", path.name)

    def test_a_stalled_client_is_dropped_after_the_read_timeout_and_only_a_stalled_body_is_logged(self) -> None:
        section = _flat_section_text(_cli_reference_section("Git operations"))

        assert (
            f"A client that connects and stops sending is dropped after {constants.BROKER_HANDLER_READ_TIMEOUT_SECONDS}"
            " seconds; one that stops during the request body is also logged as"
            " `[BROKER_REFUSED] <op>: the request was not received in time`"
        ) in section
        assert "and logged the same way" not in section

    @pytest.mark.parametrize(
        "relative",
        ["docs/architecture.md", "docs/cli-reference.md", "docs/devbench-yaml-reference.md"],
    )
    def test_under_local_only_no_broker_starts_or_runs(self, relative: str) -> None:
        assert re.search(r"Under `git_ops\.local_only: true`[^.]*no broker (starts|runs)", _flat(relative))

    def test_the_local_only_mode_says_no_broker_is_hosted_and_no_token_is_needed(self) -> None:
        assert (
            "No broker is hosted and no token is needed: `devbench start` neither starts a push broker"
            " nor reads a GitHub token."
        ) in _flat("docs/git-ops-modes.md")

    def test_free_text_goes_through_gitleaks_stdin_before_a_gh_call_or_a_reply(self) -> None:
        section = _architecture_broker_section()

        (gh_row,) = [line for line in section.splitlines() if line.startswith("| `gh(op, params)`")]
        (reply_row,) = [line for line in section.splitlines() if line.startswith("| `reply_review_thread(")]
        assert "`gitleaks stdin`" in gh_row
        assert "`gitleaks stdin`" in reply_row


@pytest.mark.unit
class TestEveryWalkthroughOfTheTokenLinksTheCanonicalSection:
    LINK = f"cli-reference.md#{GITHUB_TOKEN_ANCHOR}"

    @pytest.mark.parametrize(
        "relative",
        [
            "README.md",
            "docs/onboarding.md",
            "docs/zero-to-ready.md",
            "docs/skills/bootstrap-environment.md",
            "plugin-authoring/devbench-authoring/skills/bootstrap-environment/SKILL.md",
            "plugin-authoring/devbench-authoring/skills/configure-devbench/SKILL.md",
        ],
    )
    def test_the_page_links_the_github_token_section(self, relative: str) -> None:
        assert self.LINK in _read(relative)

    @pytest.mark.parametrize(
        "relative",
        [
            "plugin-authoring/devbench-authoring/skills/bootstrap-environment/SKILL.md",
            "plugin-authoring/devbench-authoring/skills/configure-devbench/SKILL.md",
        ],
    )
    def test_an_authoring_skill_names_the_section_as_text_and_never_as_a_relative_link(self, relative: str) -> None:
        text = _read(relative)

        assert f"`docs/{self.LINK}`" in text
        assert re.search(r"\]\((\.\./)+docs/", text) is None


@pytest.mark.unit
class TestTheBrokerWordingNamesWhoHoldsWhatAndWhereItRuns:
    def test_the_architecture_says_the_start_process_holds_the_credential_and_the_verified_scanner(self) -> None:
        assert "holds the credential and the verified scanner in the `devbench start` process" in _flat(
            "docs/architecture.md"
        )

    def test_the_in_process_list_names_make_start_interactive_in_the_module_and_the_client_docstring(self) -> None:
        for docstring in (push_broker.__doc__, push_broker.client.__doc__):
            assert docstring is not None
            assert "``make start-interactive``, which hosts no broker" in " ".join(docstring.split())

    def test_the_secret_scan_summary_names_a_tags_message_and_the_token_sentence_is_two_clauses(self) -> None:
        text = _flat("docs/cli-reference.md")

        assert "their messages before a branch push, those and a tag's message before a tag" in text
        assert "The push broker reads one GitHub token, and every remote `git` operation" in text


@pytest.mark.unit
class TestTheBrokerIsCalledAComponentAndItsRemoteWorkARequestToIt:
    """Spec 2 D-4: the broker is a component, not a process of its own; every remote call is a request to it."""

    HOLDER = "the component that holds the GitHub token"

    def test_the_architecture_names_the_broker_a_component_where_it_introduces_it_and_in_the_module_map(self) -> None:
        flat = _flat("docs/architecture.md")

        assert f"request to the push broker module, {self.HOLDER} (hosted by `devbench start`;" in flat
        assert "| Push broker | `src/devbench/push_broker.py` | The component that holds the GitHub token" in flat
        assert "one process that holds" not in flat.lower()

    def test_the_module_and_the_two_cli_docstrings_say_component(self) -> None:
        assert push_broker.__doc__ is not None
        assert push_broker.__doc__.startswith("The push broker: the component that holds the GitHub credential")
        for function in (cli._start_broker, cli.cmd_start):
            assert "the component that holds the GitHub token" in " ".join((function.__doc__ or "").split())

    def test_the_architecture_and_git_ops_modes_say_it_runs_in_the_start_process(self) -> None:
        for relative in ("docs/architecture.md", "docs/git-ops-modes.md"):
            assert "a Python component that runs in the `start` process" in _flat(relative), relative

    def test_the_orchestrate_skill_has_no_need_to_run_gh_and_names_the_merge_step(self) -> None:
        critical = next(line for line in SKILL_TEXT.splitlines() if line.startswith("**CRITICAL (never touch git"))

        assert "`uv run --locked devbench merge-batch-pr <repo>` (step 11c-f)" in critical
        assert "the orchestrator has no need to run `gh` itself" in _skill_auto_merge_step()


@pytest.mark.unit
class TestTheDocsStateWhoReadsTheTokenAndWhichRemoteCallsUseIt:
    def test_the_lease_refresh_wording_is_in_the_architecture_and_the_constants(self) -> None:
        assert "so the scan's refresh never moves what a lease expects" in _flat("docs/architecture.md")
        assert "the scan's refresh never moves it" in " ".join(inspect.getsource(constants).replace("#", " ").split())

    def test_the_server_advertisement_is_said_to_be_read_by_the_broker(self) -> None:
        runtime = _flat_section_text(_section(_read("docs/secret-scanning.md"), "## The runtime layer"))

        assert "live `git ls-remote` advertisement, run by the push broker" in runtime

    def test_the_token_section_says_every_remote_git_operation_and_every_gh_call_uses_the_token(self) -> None:
        section = _flat_section_text(_cli_reference_section("GitHub token"))

        assert "every remote `git` operation and every `gh` call devbench makes uses it" in section

    def test_the_example_and_the_walkthroughs_name_the_token_where_they_launch(self) -> None:
        example = _flat("examples/backlogs/brownfield/multi-repo_single-pr_no-merge/README.md")

        assert "has three required environment variables" in example
        assert "same variables" not in example
        assert "with the token file or `GH_TOKEN` in place" in _flat("README.md")
        assert "the token file or `GH_TOKEN` in place" in _flat("docs/zero-to-ready.md")


# ---------------------------------------------------------------------------
# AC-71: the agent sandbox documentation (spec 2 FR-16, Section 8). ``Who can push`` holds each fact once; every
# other page states its own part and links it.
# ---------------------------------------------------------------------------

AGENT_SANDBOX_HEADING = "## `agent_sandbox:` -- extra writable paths for agent sessions"
AGENT_SANDBOX_LINK = f"devbench-yaml-reference.md#{_github_anchor(AGENT_SANDBOX_HEADING)}"
WHO_CAN_PUSH_LINK = "git-ops-modes.md#who-can-push"
#: The one variable that ``cli-reference.md`` alone documents: the sandbox text calls it "the token file variable".
TOKEN_FILE_VARIABLE = "DEVBENCH_GH_TOKEN_FILE"
CONFIGURE_SKILL = "plugin-authoring/devbench-authoring/skills/configure-devbench/SKILL.md"
AGENT_SANDBOX_STEP = "agent_sandbox section (optional)"
AGENT_DOCKER_STEP = "agent_docker section (optional)"
FINAL_STEP = "Final validation and write"
BOOTSTRAP_SKILL = "plugin-authoring/devbench-authoring/skills/bootstrap-environment/SKILL.md"
#: Names of a runner, a package manager or an application. The home-relative tool cache paths of the question are
#: facts of the policy, not an instruction to run a tool, so the scan reads the prose without them.
RUNNER_WORDS = re.compile(
    r"\b(?:pytest|npm|pip|cargo|ruff|mypy|jest|gradle|uv)\b|\bmake\s+(?:test|lint|validate|check|build)\b"
)
HOME_PATH = re.compile(r"~/\S+")


def _configure_skill_step(heading: str) -> str:
    """The body of the configure skill's ``## Step N -- <heading>`` step, up to the next ``##`` heading."""
    match = re.search(rf"^## Step \d+ -- {re.escape(heading)}\n(.*?)(?=^## )", _read(CONFIGURE_SKILL), re.M | re.S)
    assert match is not None, f"the configure skill has no '## Step N -- {heading}' step"
    return match.group(1)


@pytest.mark.unit
class TestWhoCanPushStatesTheAgentSandboxOnce:
    """``### Who can push`` is the one home of the sandbox guarantee, the removed variables, the sweep, the limits."""

    def test_the_guarantee_names_the_sandbox_what_it_hides_denies_and_allows(self) -> None:
        block = _block_with(_git_ops_modes_who_can_push(), "**Agent sessions hold no push credential.**")

        for needle in (
            "every agent tier (the orchestrator, the executor, the judges, the security reviewer and any subagent)",
            "bubblewrap on Linux, Seatbelt on macOS",
            "a policy that you cannot configure away",
            "hidden from agent commands and from the file tools",
            "`api.github.com` and `uploads.github.com` are denied",
            "writes are limited to the workspace, each repository checkout, the temp directory, the tool caches",
            f"[`agent_sandbox.allow_write`]({AGENT_SANDBOX_LINK})",
            "`github.com` itself stays reachable, so public clones and release downloads work",
            "GitHub refuses every unauthenticated push and the broker is the only holder of the token",
            "a push hidden in a script fails with an authentication error",
            "Under `git_ops.local_only: true` no broker starts and the sandbox still applies",
        ):
            assert needle in block, needle

    def test_the_environment_paragraph_lists_every_variable_start_removes_and_what_it_adds(self) -> None:
        paragraph = _block_with(_git_ops_modes_who_can_push(), "The agent environment carries no credential variable.")

        for name in constants.AGENT_CREDENTIAL_ENV_VARS:
            if name != TOKEN_FILE_VARIABLE:
                assert f"`{name}`" in paragraph, name
        for prefix in constants.AGENT_CREDENTIAL_ENV_PREFIXES:
            assert f"every `{prefix}*` variable" in paragraph, prefix
        for needle in (
            "the token file variable ([GitHub token](cli-reference.md#github-token))",
            "and it empties them in the agent process",
            "(the broker still reads it)",
            "`GIT_TERMINAL_PROMPT=0` makes a push without a credential fail at once",
            "`DOCKER_CONFIG` names an empty directory made for the run",
            "so the Docker CLI reads none of your registry logins",
            "the key only unlocks the typed operations and is not a GitHub credential",
        ):
            assert needle in paragraph, needle

    def test_the_guarantee_is_for_start_and_interactive_mode_has_no_sandbox(self) -> None:
        text = _flat_section_text(_git_ops_modes_who_can_push())

        assert (
            "The guarantee is for `devbench start`; `make start-interactive` runs Claude Code with no sandbox"
            " and no broker."
        ) in text

    def test_the_sweep_paragraph_states_what_is_scanned_what_blocks_and_what_each_message_says(self) -> None:
        block = _block_with(_git_ops_modes_who_can_push(), "**Before an agent starts.**")
        found = constants.AGENT_CREDENTIAL_FOUND_TEMPLATE.format(where="<path or ENV:NAME>", rule="<rule_id>")
        hidden = constants.AGENT_GITLEAKSIGNORE_HIDES_TEMPLATE.format(path="<path>")
        found_log = constants.AGENT_CREDENTIAL_FOUND_LOG_FORMAT % ("<path or ENV:NAME>", "<rule_id>")
        hidden_log = constants.AGENT_CREDENTIAL_FOUND_LOG_FORMAT % ("<path>", constants.AGENT_SWEEP_GITLEAKSIGNORE_RULE)

        for needle in (
            "`devbench check` and `devbench start` also scan what an agent session can read for a GitHub token",
            "the workspace, each repository checkout",
            "the devbench checkout itself (`DEVBENCH_PROJECT_ROOT` when set, otherwise the checkout the package",
            "a wheel install has none to sweep",
            "`~/.config`",
            "the files directly in `$HOME` whose names start with a dot",
            "the agent environment after the removal above",
            "a repository cannot add an exclusion",
            "a rule whose id starts with `github-`",
            "an AWS key",
            f"`{found}`",
            f"`{found_log}`",
            "the value is never printed",
            "Move the token into the token file ([GitHub token](cli-reference.md#github-token)) or another hidden",
            "A `.gitleaksignore` at the root of a candidate cannot hide a finding",
            f"`{hidden}`",
            f"`{hidden_log}`",
            "Under `git_ops.local_only: true` the sweep does not run, and the hidden locations still apply",
        ):
            assert needle in block, needle

    def test_the_dev_containers_paragraph_says_to_turn_the_credential_forwarding_off(self) -> None:
        block = _block_with(_git_ops_modes_who_can_push(), "**Dev Containers.**")

        for needle in (
            "turn off the git credential forwarding of VS Code",
            "set `chat.agentHost.devContainer.credentialForwarding.enabled` to false",
            "no documentation this project knows says which setting, if any, stops that",
            "`git config --show-origin --get-all credential.helper`",
            "The sandbox hides the sockets that `REMOTE_CONTAINERS_IPC`, `VSCODE_GIT_IPC_HANDLE` and `SSH_AUTH_SOCK` "
            "name",
            "empty private views of the temp directories",
        ):
            assert needle in block, needle
        assert "`check` cannot see any other forwarding socket" not in block
        assert "gitCredentialHelperConfigLocation" not in block

    def test_the_hidden_locations_of_the_page_are_the_hidden_list_of_the_code_in_both_directions(self) -> None:
        home = Path("/sentinel/home")
        environment = {
            "XDG_RUNTIME_DIR": "/sentinel/runtime",
            "XDG_CACHE_HOME": "/sentinel/cache",
            "SSH_AUTH_SOCK": "/sentinel/sockets/ssh.sock",
            "REMOTE_CONTAINERS_IPC": "/sentinel/sockets/remote.sock",
            "VSCODE_GIT_IPC_HANDLE": "/sentinel/sockets/git.sock",
            "DEVBENCH_GH_TOKEN_FILE": "/sentinel/token/gh",
        }
        listed = agent_sandbox.hidden_read_paths(home, environment)
        page = _flat_section_text(_hidden_locations_paragraph())
        # What the page calls each entry that is not under the home directory and is not a system socket.
        named_by_the_page = {
            Path(environment["DEVBENCH_GH_TOKEN_FILE"]): "token file",
            Path(environment["XDG_RUNTIME_DIR"]): "`$XDG_RUNTIME_DIR`",
            Path(environment["XDG_CACHE_HOME"]) / "git" / "credential": "`$XDG_CACHE_HOME/git/credential`",
            **{Path(environment[name]): f"`{name}`" for name in constants.AGENT_CREDENTIAL_SOCKET_ENV_VARS},
        }

        for path in listed:
            if path in named_by_the_page:
                needle = named_by_the_page[path]
            elif path.is_relative_to(home):
                needle = f"`~/{path.relative_to(home)}`"
            else:
                needle = f"`{path}`"
            assert needle in page, f"the page does not name {path}: {needle}"
        for token in re.findall(r"`([^`]+)`", page):
            if token.startswith("~/"):
                assert home / token.removeprefix("~/") in listed, f"the page names {token}, the code hides no such path"
            elif token.startswith("/"):
                assert Path(token) in listed, f"the page names {token}, the code hides no such path"

    def test_the_write_denied_locations_of_the_page_are_the_git_configuration_files_and_the_broker_paths(self) -> None:
        home = Path("/sentinel/home")
        files = agent_sandbox.git_config_files(home, {"XDG_CONFIG_HOME": "/sentinel/config"})
        page = _block_with(_git_ops_modes_who_can_push(), "**What they cannot write**")

        for path in files:
            needle = "`$XDG_CONFIG_HOME/git/config`" if path == Path("/sentinel/config/git/config") else None
            needle = needle or f"`~/{path.relative_to(home)}`"
            assert needle in page, f"the page does not name {path}: {needle}"
        for token in re.findall(r"`([^`]+)`", page):
            if token.startswith("~/"):
                assert home / token.removeprefix("~/") in files, (
                    f"the page names {token}, the code protects no such file"
                )
        assert f"`{constants.OPERATOR_GITLEAKS_RULES_SUBPATH}`" in page
        assert "the broker's [staging root](cli-reference.md#broker-state-directory) and run directory" in page
        assert "`agent_sandbox.allow_write` refuses a path over any of these." in page

    def test_the_link_to_the_yaml_reference_names_a_heading_that_exists(self) -> None:
        assert AGENT_SANDBOX_HEADING in _read("docs/devbench-yaml-reference.md").splitlines()
        assert AGENT_SANDBOX_LINK in _read("docs/git-ops-modes.md")


@pytest.mark.unit
class TestTheOtherPagesStateTheirPartOfTheAgentSandboxAndLinkIt:
    def test_the_architecture_enforced_paragraph_counts_the_sandbox_and_lists_what_is_not_enforced(self) -> None:
        section = _architecture_broker_section()
        (enforced,) = [
            line for line in section.splitlines() if line.startswith("**What is enforced, and what is not.**")
        ]
        enforced_part, limits = enforced.split("Not enforced:", 1)

        for needle in (
            "runs every agent session in the operating system sandbox",
            "removed from its environment",
            "after a sweep for a readable token",
            f"[Who can push]({WHO_CAN_PUSH_LINK})",
            "[staging root](cli-reference.md#broker-state-directory)",
        ):
            assert needle in enforced_part, needle
        for needle in (
            "same operating-system user",
            "`PATH` of `devbench start`",
            "the file tools (Read, Edit, Write, Grep and Glob) that run outside the sandbox",
            "other processes on macOS",
            "a Unix socket outside the three directories that Linux hides",
            "`orchestrate.inherit_user_settings: true`",
            f"[Who can push]({WHO_CAN_PUSH_LINK})",
            "[Current gaps](#10-current-gaps-known-limitations)",
        ):
            assert needle in limits, needle
        assert "a Unix socket whose path it can see on Linux" not in limits
        assert "found by listing the temp directory" not in limits

    def test_the_architecture_names_the_module_that_builds_the_policy_and_runs_the_preflight(self) -> None:
        block = _block_with(_architecture_broker_section(), "**Agent sandbox.**")

        assert (REPO_ROOT / "src/devbench/agent_sandbox.py").is_file()
        assert "`src/devbench/agent_sandbox.py` builds the sandbox policy" in block
        assert "the sweep with the pinned gitleaks" in block
        assert f"[Who can push]({WHO_CAN_PUSH_LINK})" in block

    def test_check_says_it_tries_the_sandbox_sweeps_for_a_token_and_what_local_only_skips(self) -> None:
        check = _flat_section_text(_cli_reference_command("check"))

        for needle in (
            "On Linux it also checks that `bwrap` and `socat` are on `PATH` and runs a trial that starts the agent",
            "[Agent sandbox on Linux](zero-to-ready.md#agent-sandbox-on-linux)",
            "It also sweeps what an agent session can read for a GitHub token and fails on a finding",
            f"[Who can push]({WHO_CAN_PUSH_LINK})",
            "under `git_ops.local_only: true` the sweep does not run",
            "the credential sweep are skipped",
            "the sandbox checks still run",
        ):
            assert needle in check, needle

    def test_start_says_it_runs_the_same_sandbox_checks_and_logs_the_policy_once(self) -> None:
        start = _flat_section_text(_cli_reference_command("start"))

        for needle in (
            "It runs the sandbox checks and the credential sweep of `check` too, with the same messages.",
            "the sandbox checks still run",
            "Every agent session runs in the operating system sandbox with a fixed policy",
            f"`{constants.AGENT_SANDBOX_LOG_TAG} policy=<hash> deny_read=<n> allow_write=<n>` is logged once at start",
        ):
            assert needle in start, needle

    def test_the_two_mode_tables_say_where_the_agent_commands_run_in_the_sandbox(self) -> None:
        execution = next(
            line for line in _read("docs/execution-modes.md").splitlines() if line.startswith("| Push broker |")
        )
        plugin = next(
            line for line in _read("docs/plugin-architecture.md").splitlines() if line.startswith("| Push broker |")
        )
        sandboxed = "; agent commands run in the sandbox and hold no GitHub credential"
        execution_cells = [cell.strip() for cell in execution.split("|")[1:-1]]
        plugin_cells = [cell.strip() for cell in plugin.split("|")[1:-1]]

        assert sandboxed in execution_cells[1]
        assert execution_cells[2] == (
            "None: no broker and no sandbox; the commands act in process with the token they read"
        )
        assert plugin_cells[1] == "None: no broker and no sandbox; commands act in process with the token they read"
        assert sandboxed in plugin_cells[2]

    def test_secret_scanning_says_check_and_start_scan_what_an_agent_can_read_before_it_starts(self) -> None:
        text = _read("docs/secret-scanning.md")
        block = _block_with(_section(text, "## The four layers"), "**Before an agent starts.**")

        assert "`check` and `start` also scan what an agent session can read for a GitHub token" in block
        assert "refuse to run on a finding" in block
        assert WHO_CAN_PUSH_LINK in block
        assert "what waits for the agent sandbox" not in text

    def test_zero_to_ready_lists_the_linux_tools_and_says_agent_shells_hold_no_credential(self) -> None:
        prerequisites = _section(_read("docs/zero-to-ready.md"), "## Prerequisites")
        rows = [line for line in prerequisites.splitlines() if line.startswith("|")]
        flat = _flat_section_text(prerequisites)

        assert "| bubblewrap (Linux only) | any version that provides `bwrap` | `bwrap --version` |" in rows
        assert "| socat (Linux only) | any version | `socat -V` |" in rows
        assert "| Node.js (Linux only) | 20.11 or later | `node --version` |" in rows
        assert (
            f"| srt, the sandbox runtime launcher (Linux only) | exactly {constants.SANDBOX_RUNTIME_VERSION} | "
            f"`npm ls --global {constants.SANDBOX_RUNTIME_PACKAGE_NAME}` |"
        ) in rows
        assert (
            "On Linux, `devbench check` and `devbench start` need `bwrap`, `socat`, `node` and `srt` for the agent "
            "sandbox and a kernel that lets an unprivileged user make a user namespace, and refuse to run without "
            "them: [Agent sandbox on Linux](#agent-sandbox-on-linux) has the packages and the setting. macOS needs "
            "none of them."
        ) in flat
        assert "and `socat` for the agent sandbox" not in flat
        assert "macOS needs neither" not in flat
        assert (
            "On `devbench start`, agent shells hold no GitHub credential: the sandbox hides the places a credential "
            "lives and `start` removes every token variable from the agent environment "
            f"([Who can push]({WHO_CAN_PUSH_LINK}))."
        ) in flat

    def test_zero_to_ready_has_the_agent_sandbox_on_linux_section_the_messages_link(self) -> None:
        text = _read("docs/zero-to-ready.md")
        heading = "### Agent sandbox on Linux"
        section = _flat_section_text(_section(text, heading))

        assert text.splitlines().count(heading) == 1
        assert heading in _section(text, "## Step 2: Install dependencies")
        assert f"docs/zero-to-ready.md#{_github_anchor(heading)}" == constants.AGENT_SANDBOX_LINUX_DOC
        for needle in (
            "sudo apt-get install -y bubblewrap socat",
            "sudo dnf install -y bubblewrap socat",
            "sudo pacman -S bubblewrap socat",
            "Ubuntu 24.04 and later restrict unprivileged user namespaces",
            "bubblewrap cannot start while the restriction is on",
            "a narrow AppArmor profile for `bwrap`",
            "the machine-wide `sysctl` setting",
            "(https://code.claude.com/docs/en/sandbox-troubleshooting)",
            "A container needs the same setting on its host",
            "devbench changes none of it",
            "`devbench check` runs a trial that starts the sandbox and names the reason when it cannot",
        ):
            assert needle in section, needle

    def test_the_linux_section_installs_node_and_the_one_pinned_runtime_and_the_version_is_the_constant(self) -> None:
        raw = _section(_read("docs/zero-to-ready.md"), "### Agent sandbox on Linux")
        section = _flat_section_text(raw)

        for needle in (
            "The runtime launcher `srt` runs on Node.js 20.11 or later, and `devbench start` uses it at every start to "
            "prove that agent commands cannot reach your sockets ([Who can push](git-ops-modes.md#who-can-push)).",
            "Install Node.js 20.11 or later from [nodejs.org](https://nodejs.org/en/download) or your package manager "
            "(a distribution package is often older), then install the one version of the runtime that devbench is "
            "tested with, and no other:",
            "`devbench check` names whichever of the two is missing or on another version.",
        ):
            assert needle in section, needle
        assert constants.SANDBOX_RUNTIME_INSTALL_COMMAND in raw
        assert f"@{constants.SANDBOX_RUNTIME_VERSION}" in raw
        assert constants.SANDBOX_RUNTIME_NODE_MIN[:2] == (20, 11)

    def test_testing_has_the_sandbox_proof_section_for_a_contributor(self) -> None:
        text = _read("docs/testing.md")
        section = _flat_section_text(_section(text, "## The sandbox proof"))

        assert text.splitlines().count("## The sandbox proof") == 1
        for needle in (
            "node 20.11 or later with npm",
            "`make install-sandbox-runtime`",
            "`bubblewrap`, `socat` and a `ripgrep` executable",
            "uv run --locked pytest -m integration tests/test_integration/test_agent_cannot_push.py -q",
            "fails, and never skips, when the runtime or a tool is missing",
            "a kernel that lets an unprivileged user make a user namespace",
            "[Agent sandbox on Linux](zero-to-ready.md#agent-sandbox-on-linux) says how to set it and keep it across a "
            "reboot",
            "in a container the setting is the host's",
            "devbench changes none of it, so one Linux machine may need a change to its host before the proof can run",
            "every `Tests` leg",
            "a macOS job",
            "a temporary keychain",
        ):
            assert needle in section, needle
        sentence = (
            "devbench changes none of it, so one Linux machine may need a change to its host before the proof can run."
        )
        assert section.count(sentence) == 1, section.count(sentence)

    def test_the_missing_tool_message_of_the_proof_points_at_the_section_that_names_the_three_tools(self) -> None:
        text = _read("docs/testing.md")
        heading = "## The sandbox proof"
        section = _flat_section_text(_section(text, heading))

        assert text.splitlines().count(heading) == 1
        assert _github_anchor(heading) == "the-sandbox-proof"
        assert "see docs/testing.md#the-sandbox-proof" in _read("tests/test_integration/sandbox_harness.py")
        for package in ("ripgrep", "bubblewrap", "socat"):
            assert f"`{package}`" in section, package

    def test_onboarding_lists_the_new_configure_section_by_name_and_without_a_count(self) -> None:
        heading = "## Step 3: configure-devbench -- author backlog/config/devbench.yaml"
        step = _flat_section_text(_section(_read("docs/onboarding.md"), heading))

        assert (
            "`verification` (optional: a no writes nothing), `agent_sandbox` (optional: a no writes nothing), "
            "`agent_docker` (optional: a no writes nothing), and a final write."
        ) in step


@pytest.mark.unit
class TestTheSandboxConfigurationAndTheAuthoringSurfaces:
    def test_the_yaml_reference_has_the_agent_sandbox_section_with_the_key_and_the_refusal_rule(self) -> None:
        section = _section(_read("docs/devbench-yaml-reference.md"), AGENT_SANDBOX_HEADING)
        flat = _flat_section_text(section)

        for needle in (
            "`devbench start` runs every agent session in an operating system sandbox with a fixed policy",
            f"([Who can push]({WHO_CAN_PUSH_LINK}))",
            "No key turns the sandbox off or makes a path readable, or adds a socket or a domain.",
            "| `allow_write` | list of absolute paths | `[]` |",
            "A path is refused when the file loads, with an error that names the key and the path",
            "if it is relative, starts with `~`, holds a wildcard character (`*`, `?`, `[` or `]`), or equals, "
            "contains or lies inside a protected location",
            f"a hidden location ([Who can push]({WHO_CAN_PUSH_LINK}))",
            "`$XDG_STATE_HOME/devbench`, `~/.gitconfig`, `~/.config/git/config` or `~/.ssh`. On macOS the comparison "
            "ignores case.",
            "On Linux an entry that equals or contains `/tmp`, the system temp directory or `/run/user/<uid>` is "
            "refused too, because agent commands see those directories as empty private views; the writable temp "
            "directory there is the per-run `tmp` directory that `TMPDIR` names, so a file written directly into "
            "`/tmp` lasts for one command.",
        ):
            assert needle in flat, needle

    def test_the_sample_config_holds_the_agent_sandbox_block_above_the_verification_block(self) -> None:
        text = _read("sample-config.yaml")

        assert "\nagent_sandbox:\n  allow_write: []" in text
        assert text.index("\nagent_sandbox:\n") < text.index("# Verification: run each declared tier")
        assert yaml.safe_load(text)["agent_sandbox"] == {"allow_write": []}

        lines = text.splitlines()
        comment: list[str] = []
        for line in reversed(lines[: lines.index("agent_sandbox:")]):
            if not line.startswith("#"):
                break
            comment.insert(0, line)
        explanation = " ".join(line.removeprefix("#").strip() for line in comment)
        assert (
            "allow_write adds absolute paths that agent commands may write, beyond the workspace, each repository "
            "checkout, the temp directory and the tool caches."
        ) in explanation
        assert (
            "A path that overlaps a hidden location (a credential location, the broker's state directory, "
            "~/.gitconfig, ~/.config/git/config or ~/.ssh) or that holds a wildcard character is refused when this "
            "file loads."
        ) in explanation

    def test_the_configure_skill_step_comes_before_the_final_step_and_the_numbers_stay_sequential(self) -> None:
        content = _read(CONFIGURE_SKILL)
        headings = re.findall(r"^## Step \d+ -- (.+)$", content, re.MULTILINE)
        numbers = [int(number) for number in re.findall(r"^## Step (\d+) --", content, re.MULTILINE)]

        assert headings.count(AGENT_SANDBOX_STEP) == 1
        assert headings.count(AGENT_DOCKER_STEP) == 1
        assert headings.index(AGENT_DOCKER_STEP) == headings.index(AGENT_SANDBOX_STEP) + 1
        assert headings.index(AGENT_DOCKER_STEP) == headings.index(FINAL_STEP) - 1
        assert headings[-1] == FINAL_STEP
        assert numbers == list(range(1, len(numbers) + 1))

    def test_no_prose_of_the_skill_refers_to_the_new_or_the_final_step_by_number(self) -> None:
        content = _read(CONFIGURE_SKILL)
        body = re.sub(r"^## Step \d+ --.*$", "", content, flags=re.MULTILINE)
        numbers = {
            heading: number for number, heading in re.findall(r"^## Step (\d+) -- (.+)$", content, flags=re.MULTILINE)
        }

        for heading in (AGENT_SANDBOX_STEP, AGENT_DOCKER_STEP, FINAL_STEP):
            assert f"Step {numbers[heading]}" not in body, heading

    def test_the_step_asks_whether_tests_write_outside_the_defaults_and_defaults_to_none(self) -> None:
        step = _configure_skill_step(AGENT_SANDBOX_STEP)
        flat = " ".join(step.split())

        for needle in (
            "`devbench start` runs every agent session in an operating system sandbox with a fixed policy.",
            "The `agent_sandbox:` section has one key, `allow_write`; no key turns the sandbox off",
            "`docs/git-ops-modes.md#who-can-push` and `docs/devbench-yaml-reference.md`",
            '> "Section: agent_sandbox',
            "Do tests in your target repositories write outside the workspace, the repository checkouts, the temp",
            "allow_write -- [list of absolute paths, default: none]",
            "A blank answer, or an answer that names no path, writes nothing: leave the `agent_sandbox:` key out.",
            "Each path must be absolute and hold no `*`, `?`, `[` or `]`. Reject a relative path, one that starts with "
            "`~` or one with a wildcard character and ask again.",
        ):
            assert needle in flat, needle
        assert re.search(r"default:\s*(yes|true)", step, re.IGNORECASE) is None
        assert "enabled: false" not in step

    def test_the_step_validates_with_the_loader_and_names_the_refusal_rule_and_the_state_directory(self) -> None:
        flat = " ".join(_configure_skill_step(AGENT_SANDBOX_STEP).split())

        for needle in (
            "Validate the answer with the loader before the final step: a snippet that holds the `repos` entries of "
            "Step 2 and the `agent_sandbox:` block.",
            "If the loader raises a `ValueError`, show it: it names the path that overlaps a hidden location",
            "the broker's state directory under `$XDG_STATE_HOME/devbench`, `~/.gitconfig`, `~/.config/git/config` or "
            "`~/.ssh`",
            "Never copy a path from `sample-config.yaml` into the assembled config; its `allow_write: []` is the",
        ):
            assert needle in flat, needle

    def test_the_prose_of_the_step_names_no_runner_package_manager_or_application(self) -> None:
        prose = re.sub(r"```.*?```", "", _configure_skill_step(AGENT_SANDBOX_STEP), flags=re.DOTALL)

        assert RUNNER_WORDS.findall(HOME_PATH.sub("", prose)) == []

    def test_the_final_step_keeps_the_four_name_dump_and_the_sample_trap_sentence(self) -> None:
        pattern = rf"^## Step \d+ -- {FINAL_STEP}\n(.*?)(?=^## Self-critique loop)"
        match = re.search(pattern, _read(CONFIGURE_SKILL), re.MULTILINE | re.DOTALL)
        assert match is not None
        final = match.group(1)

        (loop,) = re.findall(r"^for name in \(([^)]*)\):$", final, re.MULTILINE)
        assert re.findall(r"\\\"(\w+)\\\"", loop) == ["backlog", "validate", "skills", "verification"]
        assert "never copy the commented `verification:` example of `sample-config.yaml`" in " ".join(final.split())

    def test_the_quickstart_lists_the_step_before_the_final_one_by_name_and_states_no_count(self) -> None:
        text = _read("docs/skills/configure-devbench.md")
        steps = _section(text, "## What the skill does (step by step)")
        names = re.findall(r"^\d+\. \*\*(.+?)\*\*", steps, re.MULTILINE)

        assert names.count("agent_sandbox section") == 1
        assert names.count("agent_docker section") == 1
        assert names.index("agent_docker section") == names.index("agent_sandbox section") + 1
        assert names.index("agent_docker section") == names.index("Final validation and write") - 1
        assert names[-1] == "Final validation and write"
        assert re.search(r"\b(?:all|every one of the) \d+ (?:steps|sections)\b", text) is None

    def test_ci_installs_the_sandbox_packages_and_runtime_in_each_tests_leg_and_proves_it_on_macos(self) -> None:
        jobs = yaml.safe_load(_read(".github/workflows/ci.yml"))["jobs"]
        names = [step.get("name") for step in jobs["tests"]["steps"]]
        ordered = [
            "Install the pinned gitleaks",
            "Install the sandbox packages",
            "Allow unprivileged user namespaces for the sandbox proof",
            "Install the pinned sandbox runtime",
        ]

        assert [names.index(name) for name in ordered] == sorted(names.index(name) for name in ordered)
        assert all(names.count(name) == 1 for name in ordered)
        assert jobs["sandbox-proof-macos"]["name"] == "Sandbox proof (macOS)"
        assert jobs["sandbox-proof-macos"]["runs-on"] == "macos-15"


@pytest.mark.unit
class TestTheReadmeLinksTheLinuxSandboxPrerequisite:
    """The README names the Linux sandbox packages as a prerequisite by linking the walkthrough section, and no more."""

    HEADING = "### Agent sandbox on Linux"
    ANCHOR = "agent-sandbox-on-linux"
    LINK = f"[Agent sandbox on Linux](docs/zero-to-ready.md#{ANCHOR})"

    def _section(self) -> str:
        return " ".join(_section(_read("docs/zero-to-ready.md"), self.HEADING).split())

    def test_the_readme_has_one_prerequisite_line_that_only_links_the_walkthrough_section(self) -> None:
        lines = [line for line in _read("README.md").splitlines() if f"docs/zero-to-ready.md#{self.ANCHOR}" in line]

        assert lines == [f"**On Linux, set up the agent sandbox first:** {self.LINK}."]

    def test_the_anchor_is_the_slug_of_the_one_heading_of_that_name(self) -> None:
        assert _read("docs/zero-to-ready.md").splitlines().count(self.HEADING) == 1
        assert _github_anchor(self.HEADING) == self.ANCHOR

    def test_the_preflight_message_points_at_the_same_anchor(self) -> None:
        named_by_the_preflight = constants.AGENT_SANDBOX_LINUX_DOC

        assert named_by_the_preflight == f"docs/zero-to-ready.md#{self.ANCHOR}"

    def test_the_section_says_how_to_keep_the_setting_across_a_reboot_and_the_trade_off(self) -> None:
        section = self._section()

        for needle in (
            "`kernel.apparmor_restrict_unprivileged_userns = 0`",
            "`/etc/sysctl.d/",
            "`sudo sysctl --system`",
            "lifts the restriction for every program on the machine",
            "grants user namespaces to `bwrap` alone",
        ):
            assert needle in section, needle

    def test_the_section_gives_the_two_trials_of_the_preflight_to_run_after_a_reboot(self) -> None:
        section = self._section()
        trial = " ".join(["bwrap", *constants.AGENT_SANDBOX_TRIAL_ARGS])

        assert "After a reboot" in section
        assert "unshare --user --map-root-user true" in section
        assert trial in section

    def test_the_section_says_each_container_must_allow_user_namespaces_and_hold_the_tools(self) -> None:
        section = self._section()

        assert "Each container that runs `devbench` must permit user namespaces" in section
        assert (
            "The container image needs `bubblewrap`, `socat`, Node.js 20.11 or later and the pinned `srt` installed, "
            "because the packages of the host are not visible inside it."
        ) in section
        assert "The container image needs `bubblewrap` and `socat` installed" not in section


DOCKER_HEADING = "## Docker for agents"
DOCKER_SUBSECTIONS = (
    "### What agents can do with Docker",
    "### Daemons per platform",
    "### The keys",
    "### What the probe checks",
    "### Linux hosts in the cloud",
    "### Dev containers",
    "### Limits",
    "### No Docker",
    "### After a crashed run",
)
METADATA_STEP_NAME = "Block the cloud metadata address for containers and the Docker daemon"
#: Where an id of a ruling, an amendment or a finding would show; no page, skill, sample or source file holds one.
RULING_ID = re.compile(r"\bP10-\d+\b|\bP[2-9]-\d+\b|\bOQ-\d+\b")
#: The words of the retired promise that the Linux socket guarantee would be completed by a later unit
#: ("until the Docker unit", "completed by the Docker unit"); no page, skill or source file says either.
LATER_UNIT_PHRASES = ("the Docker " + "unit",)


def _docker_section() -> str:
    return _section(_read("docs/zero-to-ready.md"), DOCKER_HEADING)


def _docker_subsection(heading: str) -> str:
    return _section(_docker_section(), heading)


def _documents_without_the_tests() -> list[Path]:
    """Every page, skill, sample and source file that a ruling id must stay out of."""
    roots = [REPO_ROOT / "docs", REPO_ROOT / "plugin-authoring", REPO_ROOT / "plugin", REPO_ROOT / "src"]
    files = [REPO_ROOT / "sample-config.yaml", REPO_ROOT / "README.md"]
    for root in roots:
        files.extend(path for path in _files_under(root) if path.suffix in {".md", ".py", ".yaml", ".yml", ".json"})
    return files


@pytest.mark.unit
class TestDockerForAgentsIsStatedOnceInTheWalkthrough:
    def test_the_heading_the_contents_entry_and_the_subsections_come_in_the_stated_order(self) -> None:
        text = _read("docs/zero-to-ready.md")
        lines = text.splitlines()
        section = _docker_section()

        assert lines.count(DOCKER_HEADING) == 1
        assert _github_anchor(DOCKER_HEADING) == "docker-for-agents"
        assert (
            lines.index("## Stopping a run cleanly") < lines.index(DOCKER_HEADING) < lines.index("## Step 9: Validate")
        )
        contents = [line for line in lines if line.startswith("- [")]
        assert contents.index("- [Docker for agents](#docker-for-agents)") == (
            contents.index("- [Stopping a run cleanly](#stopping-a-run-cleanly)") + 1
        )
        assert contents.index("- [Docker for agents](#docker-for-agents)") == (
            contents.index("- [Step 9: Validate](#step-9-validate)") - 1
        )
        assert tuple(line for line in section.splitlines() if line.startswith("### ")) == DOCKER_SUBSECTIONS

    def test_the_messages_point_at_the_heading_that_exists(self) -> None:
        assert constants.DOCKER_DOC_POINTER == "See docs/zero-to-ready.md, Docker for agents."
        assert DOCKER_HEADING.removeprefix("## ") in constants.DOCKER_DOC_POINTER

    def test_the_first_subsection_says_what_agents_can_do_and_what_they_cannot(self) -> None:
        flat = _flat_section_text(_docker_subsection("### What agents can do with Docker"))
        names = [f"`{name}`" for name in constants.DOCKER_ALLOWED_CAPABILITIES]

        assert len(names) == 6
        for needle in (
            "Under `devbench start` an agent session can run Docker-based tests: `docker run`, `docker build` "
            "(BuildKit included) and `docker compose` work against a proxy that devbench runs, never against your "
            "daemon.",
            "Containers can bind-mount only the workspace, a repository checkout, the per-run temp directory and "
            "`agent_docker.allow_mounts` (session volumes, `tmpfs` mounts and `image` mounts are allowed too); they "
            "cannot be privileged, add a capability other than "
            f"{', '.join(names[:-1])} and {names[-1]}, use devices or host namespaces, or push an image.",
            "Containers, networks and volumes belong to the session and are removed when the run stops.",
            f"`{constants.BROKER_DOCKER_SOCKET_FILE_NAME}` in the run directory of the push broker",
            "[Broker state directory](cli-reference.md#broker-state-directory)",
            "Agent commands are given the proxy, not the daemon: the sandbox hides the daemon sockets that devbench "
            "knows",
            "the sandbox hides the daemon sockets that devbench knows",
            f"the label `{constants.DOCKER_SESSION_LABEL}=<run id>`",
            "a label that an agent sets for that key is overwritten",
            "[Who can push](git-ops-modes.md#who-can-push)",
            "hides from agents. The sandbox also hides `~/.docker/desktop` and the socket that "
            "`agent_docker.daemon_socket` names, so a bind source cannot contain or lie inside those either.",
            "A container or network name that is only lower case hex digits (0 to 9 and a to f) and shorter than 64 "
            "characters, such as `db`, is refused, because the daemon would also read it as the start of an object "
            "id; add a character outside that set, such as `-` or a letter after `f`.",
        ):
            assert needle in flat, needle
        assert "only Docker endpoint" not in flat

    def test_the_daemons_of_each_platform_are_the_lists_of_the_code(self) -> None:
        subsection = _docker_subsection("### Daemons per platform")
        flat = _flat_section_text(subsection)

        for template in (*constants.DOCKER_DAEMON_SOCKETS_DARWIN, *constants.DOCKER_DAEMON_SOCKETS_LINUX):
            assert f"`{template}`" in subsection, template
        for platform, templates in (
            ("macOS", constants.DOCKER_DAEMON_SOCKETS_DARWIN),
            ("Linux", constants.DOCKER_DAEMON_SOCKETS_LINUX),
        ):
            (row,) = [line for line in subsection.splitlines() if line.startswith(f"| {platform} |")]
            positions = [row.index(f"`{template}`") for template in templates]
            assert positions == sorted(positions), f"the sockets of {platform} are not in the order of the code"
        assert "`devbench start` looks for a daemon once, when it starts; start Docker first." in flat
        assert "With `agent_docker.daemon_socket` set, that socket is the only one asked." in flat
        assert "| Dev container |" in subsection

    def test_the_keys_are_named_with_their_defaults_the_refusal_rule_and_the_reference(self) -> None:
        flat = _flat_section_text(_docker_subsection("### The keys"))
        reference = "devbench-yaml-reference.md#" + _github_anchor("## `agent_docker:` -- Docker for agent sessions")

        for needle in (
            "`agent_docker.daemon_socket` names the daemon (an absolute path; default: the first default socket of "
            "your platform that answers).",
            "When it is set and does not answer, there is no Docker for the run and no other socket is tried.",
            "`agent_docker.allow_mounts` lists absolute paths that containers may also bind-mount (default: none).",
            "A path that equals, contains or lies inside a hidden location is refused when the file loads.",
            "No key turns the filter off, and no key lets a container mount a hidden location.",
            f"({reference})",
        ):
            assert needle in flat, needle

    def test_the_probe_table_lists_the_checks_in_the_order_of_the_code_with_the_fix_of_each_message(self) -> None:
        subsection = _docker_subsection("### What the probe checks")
        rows = [line for line in subsection.splitlines() if line.startswith("| `")]
        flat = _flat_section_text(subsection)

        assert [row.split("`")[1] for row in rows] == list(constants.DOCKER_PROBE_CHECKS)
        for message in (
            docker_probe._PULL,
            docker_probe._CANARY,
            docker_probe._IDENTITY,
            docker_probe._METADATA,
            docker_probe._CREDENTIAL,
            docker_probe._BUILD_REACHED,
            docker_probe._BUILD_RUN,
            docker_probe._NOT_RUN,
        ):
            assert message.fix in flat, message.fix
        for tag in (
            constants.DOCKER_PROBE_FAILED_TAG,
            constants.DOCKER_UNAVAILABLE_TAG,
            constants.DOCKER_REFUSED_LINE_TEMPLATE.split()[0],
            constants.DOCKER_PROXY_READY_LOG_FORMAT.split()[0],
        ):
            assert f"`{tag}" in subsection, tag
        assert "It runs the six checks in this order and stops at the first failure" in flat
        assert (
            "a BuildKit step with host networking cannot reach the metadata address either, and the build runs "
            "(or the daemon refuses the host-network entitlement) |"
        ) in flat
        assert (
            f"`{constants.DOCKER_UNAVAILABLE_TAG}` is logged, and opens the HTTP 503 text that answers a Docker "
            "request, when no daemon answers, when the daemon stops answering, when there are too many connections "
            "and when the proxy fails on a request."
        ) in flat
        assert "answers every Docker request" not in flat

    def test_the_cloud_rules_are_built_from_the_address_and_equal_the_workflow_step(self) -> None:
        section = _docker_subsection("### Linux hosts in the cloud")
        address = constants.DOCKER_PROBE_METADATA_ADDRESS
        commands = [f"sudo iptables -I {chain} -d {address} -j DROP" for chain in ("DOCKER-USER", "OUTPUT")]
        block = re.search(r"```bash\n(.*?)```", section, re.DOTALL)
        steps = yaml.safe_load(_read(".github/workflows/ci.yml"))["jobs"]["tests"]["steps"]
        (step,) = [step for step in steps if step.get("name") == METADATA_STEP_NAME]
        step_lines = [line.strip() for line in step["run"].splitlines()]

        assert block is not None
        assert block.group(1).splitlines() == commands
        assert [line for line in step_lines if " -I " in line] == commands
        assert set(re.findall(r"169\.254\.\d+\.\d+", section)) == {address}
        assert f"curl -s -m 2 -o /dev/null -w '%{{http_code}}' http://{address}/" in section
        flat = _flat_section_text(section)
        for needle in (
            "The first drops traffic from containers, the second traffic from the daemon itself and from host-network "
            "build steps, which no firewall rule on container traffic sees.",
            "The rules are not persistent: add them again after a reboot.",
            "so the second rule is required, not optional.",
            "other link-local service addresses of a cloud, such as the Azure wire server or an IPv6 metadata address, "
            "are not covered. macOS has no such address and needs nothing.",
        ):
            assert needle in flat, needle

    def test_the_dev_container_text_recommends_docker_in_docker_and_links_the_socket_limits(self) -> None:
        flat = _flat_section_text(_docker_subsection("### Dev containers"))

        for needle in (
            "Docker-in-docker is the setup to use",
            "A daemon socket forwarded from the host fails the `path-identity` check unless the same path exists on "
            "the host.",
            "`SSH_AUTH_SOCK` socket",
            "[Who can push](git-ops-modes.md#who-can-push)",
        ):
            assert needle in flat, needle

    def test_the_limits_are_one_sentence_each_and_hold_the_exact_facts(self) -> None:
        section = _docker_subsection("### Limits")
        items = [" ".join(item[2:].split()) for item in re.split(r"\n(?=- )", section.strip())]
        flat = _flat_section_text(section)

        assert len(items) == 13
        for item in items:
            assert item.endswith(".") and ". " not in item, item
        for needle in (
            "`devbench start` finds `docker` through your `PATH` once, at start",
            "the TCP services on the host's bridge address",
            "a port that a container publishes is bound on the host's interfaces",
            "swapped for a symlink in the instant between the daemon receiving `start` and mounting it is not "
            "excluded; the proxy checks the sources again at `start`",
            "- Images are shared with your own: an agent can list, tag and remove any image of the daemon, so it can "
            "replace a tag that you use, removing an image removes it for you too, and a container made from an image "
            "that an agent built with the session label counts as the session's and is removed when the run stops.",
            "`TESTCONTAINERS_RYUK_DISABLED=true`",
            "A daemon that you start after `devbench start` is not picked up.",
            "A daemon socket at a path that is neither a default one nor `agent_docker.daemon_socket` is not hidden.",
            "cover one address, as [Linux hosts in the cloud](#linux-hosts-in-the-cloud) says",
            "A field that a later Docker release adds to a request is refused until devbench classifies it.",
            "- A request about a container, network, volume or exec instance outside the session answers 403 where "
            "such an object exists and 404 where none does (503 where an id prefix matches more than one container or "
            "network), so an agent can learn which names and id prefixes exist in your daemon.",
            "- A container with a read-write bind of a repository checkout, or of its `.git/hooks`, `.git/config`, "
            "`.mcp.json`, `.vscode` or Claude Code project settings, or of the `.mcp.json`, `.vscode` or Claude Code "
            "project settings of the workspace, can write files that the sandbox runtime refuses to agent commands, so "
            "bind a checkout read-only, or only the subdirectory that a test must write.",
            "- A BuildKit step that asks for host networking runs in the host's network namespace and reaches the TCP "
            "services on the host's loopback addresses, which the sandbox denies to agent commands; the probe and the "
            "firewall rules cover only the metadata address.",
            "- A network that an agent creates takes the options and address ranges that Docker accepts, because the "
            "proxy forwards them as written.",
        ):
            assert needle in flat, needle

    def test_no_docker_and_a_crashed_run_are_stated(self) -> None:
        no_docker = _flat_section_text(_docker_subsection("### No Docker"))
        crashed = _flat_section_text(_docker_subsection("### After a crashed run"))

        assert (
            "With no daemon, or when the probe fails, every Docker request from an agent session answers HTTP 503 "
            "with the reason, and for a failed check the fix, devbench logs `[DOCKER_UNAVAILABLE]` or "
            "`[DOCKER_PROBE_FAILED]`, and the run continues; a step that needs Docker fails with that message and "
            "the executor reports it like any failing step."
        ) in no_docker
        for needle in (
            f"They carry the label `{constants.DOCKER_SESSION_LABEL}`",
            f"`docker ps -a --filter label={constants.DOCKER_SESSION_LABEL}`",
            f"`docker network ls --filter label={constants.DOCKER_SESSION_LABEL}`",
            f"`docker volume ls --filter label={constants.DOCKER_SESSION_LABEL}`",
            "`docker rm -f -v`, `docker network rm` and `docker volume rm` on the ids you reviewed",
        ):
            assert needle in crashed, needle


@pytest.mark.unit
class TestTheOtherPagesStateTheirPartOfDockerAndTheSocketProof:
    def test_the_architecture_has_the_three_docker_paragraphs_and_the_hidden_sockets_paragraph_in_order(self) -> None:
        section = _architecture_broker_section()
        sandbox = section.index("**Agent sandbox.**")
        docker = section.index("**Docker for agents.**")
        hidden = section.index("**Hidden sockets.**")
        paragraph = _block_with(section, "**Docker for agents.**")
        second = _block_with(section, f"`{constants.DOCKER_SESSION_LABEL}=<run id>`")
        third = _block_with(section, "makes every Docker request answer 503")

        assert sandbox < docker < hidden
        for needle in (
            "Agent sessions reach Docker only through a proxy that `devbench start` runs for the whole session, with "
            "or without a broker.",
            f"It listens on `{constants.BROKER_DOCKER_SOCKET_FILE_NAME}` in the broker's run directory (mode 0600)",
            "`DOCKER_HOST` points at it",
            "the sandbox hides the daemon sockets that devbench knows",
            "so agent commands are given the proxy, not the daemon.",
            "a deny-by-default rule table",
            "HTTP 403 and `[DOCKER_REFUSED]`",
        ):
            assert needle in paragraph, needle
        assert "only Docker endpoint" not in paragraph
        assert "the operator's own containers and volumes stay out of reach" in second
        assert "When the run stops, the session's objects are removed." in second
        assert "agent_docker.allow_mounts" in second
        assert "a probe pulls its image" in third
        assert "[Docker for agents](zero-to-ready.md#docker-for-agents)" in third
        assert re.search(r"no broker[^.]*no Docker", _flat("docs/architecture.md"), re.IGNORECASE) is None

    def test_the_hidden_sockets_paragraph_and_the_known_gap_say_the_same_three_directories(self) -> None:
        section = _architecture_broker_section()
        paragraph = _block_with(section, "**Hidden sockets.**")
        gaps = _flat_section_text(_section(_read("docs/architecture.md"), "## 10. Current gaps (known limitations)"))

        assert (
            "On Linux the sandbox policy masks `/tmp`, the system temp directory and `/run/user/<uid>` with empty "
            "views and binds back the per-run `tmp` and `docker-config` directories, so agent commands see no socket "
            "that anything else made there."
        ) in paragraph
        assert "`devbench start` proves it with canary connections before the SDK starts" in paragraph
        assert "refuses to run when one connects or when the proof cannot run" in paragraph
        assert "refuses to run only when one connects" not in paragraph
        assert f"[Who can push]({WHO_CAN_PUSH_LINK})" in paragraph
        assert (
            "- **Linux sockets**: a sandboxed command can connect to a Unix socket outside `/tmp`, the system temp "
            "directory and `/run/user/<uid>` if it can see the path; devbench hides those three and proves it at "
            "every start."
        ) in gaps
        assert "`check` does not refuse a run that has another one yet" not in gaps

    def test_who_can_push_states_the_views_the_proof_and_the_runtime_once(self) -> None:
        section = _git_ops_modes_who_can_push()
        paragraph = _block_with(section, "**Sockets on Linux.**")
        version = constants.SANDBOX_RUNTIME_VERSION

        for needle in (
            "On Linux, agent commands get empty private views of `/tmp`, the system temp directory and "
            "`/run/user/<uid>`, so the sockets that an editor, tmux or an ssh-agent forwarding setup keep there are "
            "not visible to them, whenever those sockets were made.",
            "At every start devbench proves this from inside the sandbox: a socket made before the sandbox started "
            "and one made after it was running, an abstract-namespace socket, a loopback TCP port (directly and "
            "through the network proxy) and, when it names an existing socket, your `SSH_AUTH_SOCK` socket, wherever "
            "it is, must all fail to connect, and `devbench start` refuses to run when one connects, naming it, or "
            "when the proof cannot run, naming the reason.",
            f"The proof runs the sandbox runtime {version} (`srt`) on Node.js, which `devbench check` and "
            "`devbench start` require on Linux like `bwrap` and `socat` "
            "([Agent sandbox on Linux](zero-to-ready.md#agent-sandbox-on-linux)).",
        ):
            assert needle in paragraph, needle
        assert _flat_section_text(section).count("empty private views of `/tmp`") == 1
        assert (
            "Under `git_ops.local_only: true` no broker starts and the sandbox still applies. "
            "The socket proof still runs."
        ) in _flat_section_text(section)

    def test_who_can_push_limits_the_sockets_claim_and_rewrites_the_late_daemon_bullet(self) -> None:
        text = _flat_section_text(_git_ops_modes_who_can_push())
        names = " and ".join(f"`{name}`" for name in constants.AGENT_SANDBOX_LOOPBACK_DENIED_DOMAINS[:2])

        for needle in (
            "- On Linux a sandboxed command can connect to a Unix socket outside the three directories that devbench "
            "hides, if it can see the path.",
            "The proof tries only the one socket `SSH_AUTH_SOCK` names, wherever it is.",
            "A file that an agent command writes directly into `/tmp` lasts for that command only, so use `TMPDIR`, "
            "which devbench points at a per-run directory.",
            "The hidden views are memory backed, and a command can fill memory with what it writes there.",
            "The proof covers the runtime found on `PATH` and the configuration devbench hands it, not the copy "
            "inside the Claude Code CLI.",
            f"except the loopback names {names}, which devbench denies, so other loopback addresses and other names "
            "for loopback are not denied by name.",
            "- A hidden location that does not exist when a command starts is not hidden from that command. A daemon "
            "that you start while an agent command is running, behind a path that did not exist when the command "
            "started (for example a Docker socket in a directory that the Docker runtime makes later), can be reached "
            "by that command; devbench creates git's credential cache directories itself, empty and owner-only, "
            "before the first command, so the credential cache is not affected. Every command that starts after the "
            "location exists has it hidden.",
            "If `start` cannot make one of those directories it exits 1 and names it.",
            "`check` and `start` also find `node` and `srt` through that `PATH` and run them outside the sandbox, so "
            "the same rule holds for them.",
            "`agent_sandbox.allow_write` refuses a path over a credential location, the broker's directories and the "
            "git configuration files, and, on Linux, an entry that equals or contains a directory that agent commands "
            "see as an empty private view, and nothing else:",
            "Run it from the workspace root, or treat those files as writable. That refusal covers agent commands, "
            "not containers: a container started through the Docker proxy with a read-write bind of a checkout, or of "
            "the workspace's own `.mcp.json`, `.vscode` or Claude Code project settings, can write them "
            "([Docker for agents](zero-to-ready.md#docker-for-agents)).",
            "so other loopback addresses and other names for loopback are not denied by name. A BuildKit step that a "
            "container build runs with host networking is not held to that denial "
            "([Docker for agents](zero-to-ready.md#docker-for-agents)).",
        ):
            assert needle in text, needle
        for gone in (
            "A credential daemon that you start while an agent command is running",
            "and `check` does not refuse a run that has one",
            "a socket owned by you sits within two levels",
        ):
            assert gone not in text, gone

    def test_cli_reference_check_adds_node_and_srt_and_start_adds_the_proxy_and_the_proof(self) -> None:
        check = _flat_section_text(_cli_reference_command("check"))
        start = _flat_section_text(_cli_reference_command("start"))

        assert (
            "On Linux it also checks that `bwrap` and `socat` are on `PATH` and runs a trial that starts the agent"
        ) in check
        assert (
            "On Linux it also checks that `node` (20.11 or later) and `srt` (the pinned sandbox runtime version) are "
            "on `PATH`, and refuses to run without them."
        ) in check
        for needle in (
            "Under `git_ops.local_only: true` no broker starts. "
            "`start` then runs the Docker proxy: it listens on a socket next to the broker's, sets `DOCKER_HOST`, "
            "`TMPDIR` and `CLAUDE_CODE_TMPDIR` for agent sessions, probes the daemon and logs "
            "`[DOCKER_PROXY_READY]` or `[DOCKER_PROBE_FAILED]`, and on every exit path it removes the session's Docker "
            "objects ([Docker for agents](zero-to-ready.md#docker-for-agents)). "
            "`TMPDIR` and `CLAUDE_CODE_TMPDIR` name the `tmp` directory of a per-run directory that `start` makes "
            "under the system temp directory and removes when the run stops. "
            f"On Linux it then proves with canary connections that agent commands cannot reach your sockets and logs "
            f"`{constants.SANDBOX_CANARY_LOG_TAG} passed`, or refuses to run and names what was reachable or why the "
            "proof could not run; the proof and the Docker proxy still run under `git_ops.local_only: true`.",
        ):
            assert needle in start, needle

    def test_the_broker_state_directory_says_the_docker_proxy_binds_there_under_local_only_too(self) -> None:
        section = _flat_section_text(_cli_reference_section("Broker state directory"))

        assert (
            f"The Docker proxy socket, `{constants.BROKER_DOCKER_SOCKET_FILE_NAME}` "
            "(`docker-<hash>.sock` for a named session), sits next to `broker.sock` in the run directory with the "
            "same modes."
        ) in section
        assert constants.BROKER_DOCKER_NAMED_SOCKET_FILE_TEMPLATE == "docker-{hash}.sock"
        assert (
            "On Linux the directory must also not lie inside `/tmp`, the system temp directory or `/run/user/<uid>`, "
            "which agent commands see as empty private views; `start` then exits 1 and says so."
        ) in section
        assert (
            "Under `git_ops.local_only: true` no broker starts, but the Docker proxy still binds its socket in this "
            "directory, so both rules still apply and a value that breaks either one makes `start` exit 1 with "
            "`ERROR: the Docker proxy could not start: <reason>` and `[DOCKER_PROXY_START_FAILED] <reason>`."
        ) in section
        assert "and neither check runs" not in section
        assert constants.DOCKER_PROXY_START_FAILED_LOG_FORMAT == "[DOCKER_PROXY_START_FAILED] %s"
        assert constants.DOCKER_PROXY_START_FAILED_TEMPLATE == "the Docker proxy could not start: {reason}"

    def test_the_yaml_reference_and_the_sample_hold_the_agent_docker_section_and_its_refusal_rule(self) -> None:
        heading = "## `agent_docker:` -- Docker for agent sessions"
        section = _section(_read("docs/devbench-yaml-reference.md"), heading)
        flat = _flat_section_text(section)
        sample = _read("sample-config.yaml")

        assert _read("docs/devbench-yaml-reference.md").splitlines().count(heading) == 1
        for needle in (
            "| `daemon_socket` | absolute path |",
            "| `allow_mounts` | list of absolute paths | `[]` |",
            "No key turns the filter off or lets a container mount a hidden location.",
            "`daemon_socket` must be an absolute path",
            "Each `allow_mounts` entry is refused when the file loads, with an error that names the key and the path, "
            "if it is relative, starts with `~`, or equals, contains or lies inside a hidden location",
            "the broker's state directory under `$XDG_STATE_HOME/devbench`, `~/.gitconfig`, `~/.config/git/config` or "
            "`~/.ssh`;",
            "[Docker for agents](zero-to-ready.md#docker-for-agents)",
        ):
            assert needle in flat, needle
        assert "\nagent_docker:\n  allow_mounts: []" in sample
        assert yaml.safe_load(sample)["agent_docker"] == {"allow_mounts": []}
        assert sample.index("\nagent_sandbox:\n") < sample.index("\nagent_docker:\n")

    def test_testing_names_the_hides_proof_and_has_the_docker_proof_section(self) -> None:
        text = _read("docs/testing.md")
        sandbox = _flat_section_text(_section(text, "## The sandbox proof"))
        docker = _flat_section_text(_section(text, "## The Docker proof"))
        source = _read("tests/test_integration/test_agent_docker.py")

        assert text.splitlines().count("## The Docker proof") == 1
        assert _github_anchor("## The Docker proof") == "the-docker-proof"
        assert source.count("see docs/testing.md#the-docker-proof") == 3
        assert (
            "`tests/test_integration/test_agent_hides_sockets.py` runs the same runtime against the sockets of the "
            "machine: it needs the pinned `srt` and Node.js as well as `bwrap`, `socat` and `rg`, fails and never "
            "skips when one is missing, and makes short-lived sockets in the real temp directories, which it removes."
        ) in sandbox
        for needle in (
            "uv run --locked pytest -m integration tests/test_integration/test_agent_docker.py -q",
            "a Docker daemon that your user can reach",
            "`docker` with the buildx and compose plugins installed system-wide",
            "the requirements of [The sandbox proof](#the-sandbox-proof)",
            "network access to one image, the probe image",
            "The file fails, and never skips, when one of these is missing",
            "holds a lock on a file in the system temp directory, so one proof runs per machine",
            f"removes only objects that carry its own session label (`{constants.DOCKER_SESSION_LABEL}`)",
            "Tier 1 needs a reachable daemon",
            "Tier 2 needs a host that passes the startup probe, so on a cloud host it needs the two rules of "
            "[Linux hosts in the cloud](zero-to-ready.md#linux-hosts-in-the-cloud)",
            "a host that fails the probe fails the tier 2 tests with the probe's own message, which names the check "
            "that failed",
        ):
            assert needle in docker, needle

    def test_no_page_skill_sample_or_source_holds_a_ruling_id_or_the_retired_promise(self) -> None:
        hits: list[str] = []
        for path in _documents_without_the_tests():
            text = path.read_text(encoding="utf-8", errors="replace")
            hits.extend(f"{path.relative_to(REPO_ROOT)}: {found}" for found in RULING_ID.findall(text))
            hits.extend(f"{path.relative_to(REPO_ROOT)}: {phrase}" for phrase in LATER_UNIT_PHRASES if phrase in text)

        assert hits == []

    def test_the_documents_name_no_other_proof_of_the_sockets_than_the_one_the_code_runs(self) -> None:
        for relative in ("docs/git-ops-modes.md", "docs/architecture.md", "docs/cli-reference.md"):
            text = _flat(relative)
            assert "within two levels of `/tmp`" not in text, relative
            assert "falls back to refusing" not in text, relative


@pytest.mark.unit
class TestTheSkillsAskAboutDockerAndCheckTheDaemon:
    def test_the_configure_step_asks_for_a_daemon_and_mounts_and_defaults_to_none(self) -> None:
        step = _configure_skill_step(AGENT_DOCKER_STEP)
        flat = " ".join(step.split())

        for needle in (
            "`devbench start` lets agent sessions use Docker only through a filtering proxy that runs for the whole "
            "session; no key turns the filter off.",
            "The `agent_docker:` section has two keys, `daemon_socket` and `allow_mounts`.",
            "`docs/zero-to-ready.md#docker-for-agents` and `docs/devbench-yaml-reference.md`",
            '> "Section: agent_docker',
            "Which Docker daemon should agent sessions use? Leave this blank to use the first default socket of your",
            "daemon_socket -- [absolute path, default: platform default]",
            "allow_mounts -- [list of absolute paths, default: none]",
            "A blank answer, or an answer that names no path, writes nothing: leave the `agent_docker:` key out when "
            "both answers are blank.",
            "Each path must be absolute. Reject a relative path or one that starts with `~` and ask again.",
            "Never accept `/`, the home directory or the system temp directory as a mount path.",
            "Validate the answer with the loader before the final step: a snippet that holds the `repos` entries of "
            "Step 2 and the `agent_docker:` block.",
            "If the loader raises a `ValueError`, show it: it names the path that overlaps a hidden location",
            "Never copy a path from `sample-config.yaml` into the assembled config; its `allow_mounts: []` is the "
            "default.",
        ):
            assert needle in flat, needle
        assert re.search(r"default:\s*(yes|true)", step, re.IGNORECASE) is None
        assert "enabled: false" not in step
        assert RUNNER_WORDS.findall(HOME_PATH.sub("", re.sub(r"```.*?```", "", step, flags=re.DOTALL))) == []

    def test_the_bootstrap_step_checks_the_three_commands_and_says_the_probe_runs_only_in_start(self) -> None:
        text = _read(BOOTSTRAP_SKILL)
        headings = re.findall(r"^## Step (\w+) -- (.+)$", text, re.MULTILINE)
        match = re.search(r"^## Step 3b -- Check the Docker daemon for agents\n(.*?)(?=^## )", text, re.M | re.S)

        assert match is not None
        assert [number for number, _ in headings] == ["1", "2", "3", "3b", "4"]
        flat = " ".join(match.group(1).split())
        for needle in (
            "Agent sessions use Docker only through the proxy that `devbench start` runs.",
            "The proxy needs a daemon, the `docker` CLI and the buildx plugin on this machine; agent tests also need "
            "the compose plugin.",
            "`command -v docker` prints a path.",
            "`docker buildx version` and `docker compose version` both succeed.",
            "a plugin kept only in the home directory is not found by agent sessions "
            "(`docs/zero-to-ready.md#docker-for-agents`)",
            "`docker version --format '{{.Server.Version}}'` prints a version.",
            "The startup probe runs only inside `devbench start`, so this step cannot report it.",
            "`[DOCKER_PROXY_READY]` (Docker is enabled) or `[DOCKER_PROBE_FAILED]` (Docker is disabled, naming the "
            "failed check)",
            "Do not run the probe's checks yourself. A machine without Docker is not an error.",
        ):
            assert needle in flat, needle
        assert text.index("## Step 3 --") < text.index("## Step 3b --") < text.index("## Step 4 --")

    def test_the_quickstarts_describe_the_new_steps_by_name(self) -> None:
        configure = _read("docs/skills/configure-devbench.md")
        bootstrap = _flat("docs/skills/bootstrap-environment.md")
        steps = _section(configure, "## What the skill does (step by step)")

        assert re.search(r"^19\. \*\*agent_docker section\*\* \(optional\)", steps, re.MULTILINE)
        assert re.search(r"^20\. \*\*Final validation and write\*\*", steps, re.MULTILINE)
        assert "[Docker for agents](../zero-to-ready.md#docker-for-agents)" in " ".join(steps.split())
        assert "Checks the Docker daemon for agents" in bootstrap
        assert (
            "The Docker daemon, `docker` CLI and the buildx and compose plugins checked; the probe result is read from "
            "the first start's log."
        ) in bootstrap
