"""AC-40: the secret-scan documentation, the install path and the single-pin rule (spec 2 FR-8, Section 8).

The gitleaks version and the four release checksums live in ``src/devbench/constants.py`` and nowhere else
that ships: no doc, skill, script or workflow repeats them, so a version bump is one pull request.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
import yaml

from devbench import constants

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
            "git ls-remote origin",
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

        assert "guard-backlog" not in self.TEXT
        assert "does not prevent an agent from editing this file" in section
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
