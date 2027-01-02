"""The verification pages state facts that the schema and the code hold: keys, flags, exit codes, files, numbers.

``docs/verification.md`` is the one home of the feature's behaviour; the yaml reference and the CLI reference describe
their own surface and link to it. Each test compares a statement in a page with the thing it describes, so a rename in
the code or the schema that leaves a page behind fails here.
"""

from __future__ import annotations

import inspect
import json
import re
from collections.abc import Iterator
from dataclasses import fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_verification.conftest import key_of, make_record

from devbench import cli, constants
from devbench.backlog.work_unit import WorkUnit
from devbench.config_loader import VerificationConfig, VerificationTierConfig, load_runtime_config
from devbench.verification import canary as canary_module
from devbench.verification import key as key_module
from devbench.verification import lookup, policy, state, stats
from devbench.verification import store as store_module
from devbench.verification.key import KeyComponents
from devbench.verification.store import VerificationRecord

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCS = REPO_ROOT / "docs"
PAGE = (DOCS / "verification.md").read_text(encoding="utf-8")
YAML_REFERENCE = (DOCS / "devbench-yaml-reference.md").read_text(encoding="utf-8")
CLI_REFERENCE = (DOCS / "cli-reference.md").read_text(encoding="utf-8")
ARCHITECTURE = (DOCS / "architecture.md").read_text(encoding="utf-8")
PLUGIN_ARCHITECTURE = (DOCS / "plugin-architecture.md").read_text(encoding="utf-8")
SAMPLE_CONFIG = (REPO_ROOT / "sample-config.yaml").read_text(encoding="utf-8")
MODES = (DOCS / "git-ops-modes.md").read_text(encoding="utf-8")
FAQ = (DOCS / "faq.md").read_text(encoding="utf-8")
SCHEMA = json.loads((REPO_ROOT / "src" / "devbench" / "config-schema.json").read_text(encoding="utf-8"))
VERIFICATION_SCHEMA = SCHEMA["properties"]["verification"]
YAML_HEADING = "## `verification:` -- run each gate once per code state"
CLI_HEADING = "### `run-verification`"
RUN_TESTS_HEADING = "### `run-tests`"
READ_UNIT_HEADING = "### `read-unit`"
READER_HEADING = "## How judges read a record"
FAST_HEADING = "## The fast tier"
COMMIT_HEADING = "## Before every commit"
COMMIT_ANCHOR = "verification.md#before-every-commit"
MODES_HEADING = "## Verification before every commit"
MODES_NEXT_HEADING = "## Secret scan before every push"
FAQ_HEADING = '### My task blocked at git-ops with "[VERIFICATION_REFUSED]" -- what do I do?'
PLUGIN_ROOT = REPO_ROOT / "plugin" / "devbench-orchestrate"
GUARD_SCRIPT = PLUGIN_ROOT / "scripts" / "guard-verification-evidence.sh"
HOOKS_JSON = PLUGIN_ROOT / "hooks" / "hooks.json"
FLAG = r"(?<![\w#-])--[a-z]+(?:-[a-z]+)*"
CANONICAL_START = "<!-- canonical-sentences:start -->"
CANONICAL_END = "<!-- canonical-sentences:end -->"
CONFIGURED_REPO = "org/repo"
REPO_BLOCK = f"repos:\n  {CONFIGURED_REPO}:\n    checkout_directory: repo\n    default_branch: main\n"
FORBIDDEN_WORDS = ("tamper-resistant", "immutable")
AUTHORING_SKILLS = REPO_ROOT / "plugin-authoring" / "devbench-authoring" / "skills"
CONFIGURE_SKILL = AUTHORING_SKILLS / "configure-devbench" / "SKILL.md"
AUTHORING_SKILL = AUTHORING_SKILLS / "spec-to-backlog" / "SKILL.md"
EDITED_TEXTS = (
    REPO_ROOT / "README.md",
    DOCS / "glossary.md",
    DOCS / "architecture.md",
    DOCS / "plugin-architecture.md",
    DOCS / "onboarding.md",
    DOCS / "skills" / "configure-devbench.md",
    DOCS / "skills" / "spec-to-backlog.md",
    CONFIGURE_SKILL,
    AUTHORING_SKILL,
)
SOURCE_ROOTS = (
    REPO_ROOT / "src" / "devbench" / "verification",
    REPO_ROOT / "src" / "devbench" / "utils" / "locking.py",
    REPO_ROOT / "tests" / "test_verification",
    GUARD_SCRIPT,
    REPO_ROOT / "tests" / "unit" / "test_guard_verification_evidence.py",
)


def section(text: str, heading: str) -> str:
    """The text under ``heading`` (a full heading line) up to the next heading of the same or a higher level."""
    level = len(heading) - len(heading.lstrip("#"))
    lines = text.splitlines()
    start = lines.index(heading)
    end = next(
        (
            index
            for index in range(start + 1, len(lines))
            if lines[index].startswith("#") and len(lines[index]) - len(lines[index].lstrip("#")) <= level
        ),
        len(lines),
    )
    return "\n".join(lines[start:end])


def slug(heading: str) -> str:
    """The anchor GitHub makes of a heading."""
    return re.sub(r"[^\w\- ]", "", heading.lstrip("#").strip().lower()).replace(" ", "-")


def schema_names(node: dict[str, Any]) -> Iterator[str]:
    """Every key name the verification schema declares, at any depth."""
    for name, child in {**node.get("properties", {}), **node.get("definitions", {})}.items():
        if name not in node.get("definitions", {}):
            yield name
        yield from schema_names(child)
    for child in node.get("patternProperties", {}).values():
        yield from schema_names(child)


def yaml_keys(node: object) -> Iterator[str]:
    if isinstance(node, dict):
        for name, child in node.items():
            yield str(name)
            yield from yaml_keys(child)


def yaml_block(text: str) -> dict[str, Any]:
    (block,) = re.findall(r"```yaml\n(.*?)```", text, re.DOTALL)
    loaded = yaml.safe_load(block)
    assert isinstance(loaded, dict)
    return loaded


def one_line(text: str) -> str:
    """``text`` with every run of whitespace, a line break included, as one space."""
    return " ".join(text.split())


def table_rows(table_section: str) -> dict[str, list[str]]:
    """The rows of the first table of ``table_section``: first cell (backticks and escapes removed) to every cell."""
    rows: dict[str, list[str]] = {}
    for line in table_section.splitlines():
        if line.startswith("| `"):
            cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", line)[1:-1]]
            rows[cells[0].strip("`").replace("\\|", "|")] = cells
    return rows


def first_column(table_section: str) -> list[str]:
    return [match[1] for match in re.finditer(r"^\| `([a-z_]+)` \|", table_section, re.MULTILINE)]


def load(tmp_path: Path, verification_yaml: str) -> Any:
    config = tmp_path / "devbench.yaml"
    config.write_text(REPO_BLOCK + verification_yaml, encoding="utf-8")
    return load_runtime_config(config, {}).verification


def test_the_yaml_reference_names_every_key_of_the_schema_and_no_other() -> None:
    documented = section(YAML_REFERENCE, YAML_HEADING)
    declared = set(schema_names(VERIFICATION_SCHEMA))
    used = set(yaml_keys(yaml_block(documented)["verification"])) - {CONFIGURED_REPO}

    assert declared == {
        "enabled",
        "tiers",
        "fast",
        "full",
        "commands",
        "timeout_seconds",
        "select",
        "select_timeout_seconds",
        "key_files",
        "exclude",
        "escalate_paths",
        "suite_wait_warning_share",
        "canary_every_n_units",
        "repos",
    }
    assert used <= declared
    assert all(re.search(rf"\b{name}\b", documented) for name in declared)


def test_the_documented_example_loads(tmp_path: Path) -> None:
    block = yaml_block(section(YAML_REFERENCE, YAML_HEADING))
    text = yaml.safe_dump({"verification": block["verification"]}).replace("org/repo:", f"{CONFIGURED_REPO}:")

    verification = load(tmp_path, text)

    assert verification.enabled is True
    assert sorted(verification.tiers) == list(constants.VERIFICATION_TIERS)
    assert sorted(verification.repos) == [CONFIGURED_REPO]
    assert (verification.suite_wait_warning_share, verification.canary_every_n_units) == (0.5, 5)


def test_the_commented_block_of_the_sample_config_loads(tmp_path: Path) -> None:
    lines = SAMPLE_CONFIG.splitlines()
    start = lines.index("# verification:")
    block = [line.removeprefix("# ").removeprefix("#") for line in lines[start:]]
    text = "\n".join(block).replace("matthew-dresden/devbench:", f"{CONFIGURED_REPO}:") + "\n"

    verification = load(tmp_path, text)

    assert verification.enabled is True
    assert verification.key_files == ("uv.lock",)
    assert (verification.suite_wait_warning_share, verification.canary_every_n_units) == (0.5, 5)


def test_the_fields_of_a_record_are_the_fields_the_page_lists() -> None:
    listed = first_column(section(PAGE, "## Records").split("`record_version` is 1.")[1])

    assert listed == [field.name for field in fields(VerificationRecord)]


def test_the_key_components_are_those_a_record_keeps() -> None:
    row = next(line for line in PAGE.splitlines() if line.startswith("| `key_components` |"))
    always = KeyComponents("", "", "", (), "").to_document()
    selected = KeyComponents("", "", "", (), "", select_sha256="a", selected_sha256="b").to_document()

    assert set(re.findall(r"`([a-z_0-9]+)`", row)) - {"key_components"} == set(selected)
    assert set(selected) - set(always) == {"select_sha256", "selected_sha256"}


def test_the_results_the_abort_reasons_and_the_versions_are_the_constants() -> None:
    rows = {line.split("|")[1].strip(): line for line in PAGE.splitlines() if line.startswith("| `")}

    assert set(re.findall(r"`(\w+)`", rows["`result`"])) - {"result"} == set(constants.VERIFICATION_RESULTS)
    assert set(re.findall(r"`(\w+)`", rows["`abort_reason`"])) - {"abort_reason", "null"} == set(
        constants.VERIFICATION_ABORT_REASONS
    )
    assert f"`record_version` is {constants.VERIFICATION_RECORD_VERSION}." in PAGE
    assert f"`key_version`, which is {constants.VERIFICATION_KEY_VERSION};" in PAGE


def test_the_layout_names_and_the_mode_are_the_constants() -> None:
    records = section(PAGE, "## Records")

    assert constants.VERIFICATION_RECORDS_DIR_NAME + "/<key>/" in records
    for name in (constants.VERIFICATION_LOCK_FILE_NAME, constants.VERIFICATION_RUNNING_FILE_NAME):
        assert f"| `{name}` |" in records
    width = "N" * constants.VERIFICATION_SEQUENCE_WIDTH
    assert f"`{width}{constants.VERIFICATION_RECORD_SUFFIX}`" in records
    assert f"`{width}{constants.VERIFICATION_LOG_SUFFIX}`" in records
    assert f"mode `{constants.VERIFICATION_RECORD_FILE_MODE:04o}`" in records
    limits = section(PAGE, "## Limits")
    assert f"directory is created with mode `{constants.VERIFICATION_DIRECTORY_MODE:04o}`" in one_line(limits)
    assert f"a log with mode `{constants.VERIFICATION_LOG_FILE_MODE:04o}`" in one_line(limits)


def test_the_numbers_in_the_pages_are_the_constants_each_in_its_one_home() -> None:
    page = one_line(PAGE)
    entry = one_line(section(CLI_REFERENCE, CLI_HEADING))
    assert f"at most {constants.VERIFICATION_DRIFT_PATHS_MAX}." in page
    assert f"first {constants.VERIFICATION_DRIFT_PATHS_MAX} paths" in page
    assert f"up to {constants.VERIFICATION_KILL_GRACE_SECONDS} seconds later" in page
    assert f"last {constants.VERIFICATION_LOG_TAIL_LINES} lines" in entry
    assert f"plus {constants.VERIFICATION_WAIT_GRACE_SECONDS} seconds" in entry
    assert f"first {constants.VERIFICATION_KEY_DISPLAY_LENGTH} hex digits" in entry
    assert f"{constants.VERIFICATION_LOG_TAIL_LINES} lines" not in page
    assert f"{constants.VERIFICATION_WAIT_GRACE_SECONDS} seconds" not in page


def test_the_exit_codes_in_the_cli_reference_are_the_constants() -> None:
    entry = section(CLI_REFERENCE, CLI_HEADING)
    documented = {int(code): text for code, text in re.findall(r"^- \*\*(\d)\*\* -- (.*)$", entry, re.MULTILINE)}

    assert sorted(documented) == [
        constants.VERIFICATION_EXIT_PASS,
        constants.VERIFICATION_EXIT_FAIL,
        constants.VERIFICATION_EXIT_USAGE,
        constants.VERIFICATION_EXIT_ABORTED,
        constants.VERIFICATION_EXIT_RUNNING,
    ]
    assert "aborted" in documented[constants.VERIFICATION_EXIT_ABORTED]
    assert "had not finished" in documented[constants.VERIFICATION_EXIT_RUNNING]
    assert "bad arguments" in documented[constants.VERIFICATION_EXIT_USAGE]


def test_the_flags_in_the_cli_reference_are_the_flags_of_the_parser() -> None:
    entry = section(CLI_REFERENCE, CLI_HEADING)
    documented = set(re.findall(r"(?<![\w#-])--[a-z]+(?:-[a-z]+)*", entry))
    parsed = set(re.findall(r'"(--[a-z-]+)"', inspect.getsource(cli._parse_verification_argv)))

    assert documented == parsed == {"--tier", "--no-cache"}


def test_the_tiers_of_the_schema_the_code_and_the_help_agree() -> None:
    declared = set(VERIFICATION_SCHEMA["definitions"]["tiers"]["properties"])
    help_text = cli._COMMANDS["run-verification"][2]

    assert declared == set(constants.VERIFICATION_TIERS)
    assert "|".join(constants.VERIFICATION_TIERS) in help_text
    assert "|".join(constants.VERIFICATION_TIERS) in section(CLI_REFERENCE, CLI_HEADING)


def test_the_marker_line_in_the_page_is_the_template() -> None:
    placeholders = {
        "tag": constants.VERIFICATION_MARKER_TAG,
        "key": "<12 hex>",
        "tier": "<tier>",
        "result": "<result>",
        "duration": "<seconds>",
        "cached": "<true|false>",
        "waited": "<seconds>",
    }
    line = re.sub(r"\{(\w+)(?::[^}]*)?\}", lambda match: placeholders[match[1]], constants.VERIFICATION_MARKER_TEMPLATE)

    assert line in PAGE
    assert constants.VERIFICATION_KEY_DISPLAY_LENGTH == 12


def canonical_block() -> str:
    assert PAGE.count(CANONICAL_START) == PAGE.count(CANONICAL_END) == 1
    return PAGE.split(CANONICAL_START)[1].split(CANONICAL_END)[0]


def test_the_audit_sentences_are_one_block_that_says_what_a_record_is_not() -> None:
    block = " ".join(canonical_block().split())

    assert block.startswith(constants.VERIFICATION_AUDIT_CLAUSE.split(":")[0])
    for statement in (
        "Agents run as the same operating-system user as devbench",
        "`bypassPermissions`",
        "A hook can cover the Write and Edit tools by name and the Bash tool by pattern",
        "guards fail open, and some have operator overrides",
        "`guard-work-unit-write.sh` allows agents to write",
        "obtain a fresh pass record",
        "A `pass` record proves that the command list of that moment exited 0 on the code state its key names",
        "`commands`, `key_files` and `exclude` are in the key, so an edit makes a new key and needs a fresh run",
        "the record that run writes can then serve later states it did not test",
        "`exclude: ['**']` leaves every untracked file and every unstaged edit out of the key",
        "a shorter `commands` list proves less",
        "A `pass` record also does not prove that the suite is meaningful, hermetic or deterministic",
    ):
        assert statement in block
    assert "this command list exited 0 on this code state at this time" not in block
    assert "make an old record serve a state it did not test" not in block


def test_the_audit_sentences_are_stated_once_and_the_short_clause_is_where_text_is_read() -> None:
    prefix = constants.VERIFICATION_AUDIT_CLAUSE.split(":")[0]
    pages = [REPO_ROOT / "README.md", *DOCS.rglob("*.md"), CONFIGURE_SKILL, AUTHORING_SKILL]
    stating = [
        page.relative_to(REPO_ROOT).as_posix()
        for page in sorted(pages)
        if "fresh pass record" in page.read_text("utf-8")
    ]

    assert stating == ["docs/verification.md"]
    assert constants.VERIFICATION_AUDIT_CLAUSE in VERIFICATION_SCHEMA["description"]
    assert constants.VERIFICATION_AUDIT_CLAUSE in cli._COMMANDS["run-verification"][2]
    assert constants.VERIFICATION_AUDIT_CLAUSE in SAMPLE_CONFIG
    assert constants.VERIFICATION_AUDIT_CLAUSE.endswith("see docs/verification.md.")
    assert prefix in PAGE


@pytest.mark.parametrize("word", FORBIDDEN_WORDS)
def test_the_issue_words_for_the_guarantee_are_not_repository_text(word: str) -> None:
    texts = [PAGE, section(YAML_REFERENCE, YAML_HEADING), section(CLI_REFERENCE, CLI_HEADING), SAMPLE_CONFIG]
    texts += [json.dumps(VERIFICATION_SCHEMA), cli._COMMANDS["run-verification"][2]]
    texts += [section(CLI_REFERENCE, RUN_TESTS_HEADING), cli._COMMANDS["run-tests"][2]]
    texts += [page.read_text(encoding="utf-8") for page in EDITED_TEXTS]

    assert all(word not in text.lower() for text in texts)


def source_files() -> list[Path]:
    return [file for root in SOURCE_ROOTS for file in ([root] if root.is_file() else sorted(root.rglob("*.py")))]


@pytest.mark.parametrize("word", FORBIDDEN_WORDS)
def test_the_issue_words_for_the_guarantee_are_not_in_the_feature_s_source_or_tests(word: str) -> None:
    files = source_files()

    assert files
    assert [file.name for file in files if word in file.read_text(encoding="utf-8").lower()] == []


def test_the_scan_covers_the_files_where_the_words_were_found() -> None:
    names = {file.name for file in source_files()}

    assert {"store.py", "state.py", "locking.py", "test_store.py", "conftest.py"} <= names
    assert {"lookup.py", "guard-verification-evidence.sh", "test_guard_verification_evidence.py"} <= names


def test_the_page_says_what_an_agent_can_and_cannot_do_with_the_marker_tag() -> None:
    page = one_line(PAGE)

    assert (
        "The three commands an agent uses to add a comment (`log-tdd`, `log-comment` and `log-verdict`) reject text "
        "that contains the tag. Other commands that take free text do not check for it yet. The marker is a "
        "convenience for a reader of the unit file; the record is the evidence."
    ) in page
    assert "cannot write the tag" not in page


def test_the_page_says_with_the_feature_off_six_things_differ() -> None:
    assert (
        "With the feature off, six things differ: `run-verification` and `verification-runs` are listed; `log-tdd`, "
        "`log-comment` and "
        f"`log-verdict` refuse text that contains `[{constants.VERIFICATION_MARKER_TAG}]`; `config-resolve` "
        "accepts `verification` and lists it among the valid fields; `run-tests` with more than one argument, which "
        "used to end in an uncaught error, now runs the tests (`--tier` and `--no-cache` are accepted and ignored) or "
        "exits 2 with a usage line, and `run-tests` with a single flag (an argument that starts with `-` and is "
        "longer than one character, such as `-x` or `--no-cache`), which used to exit 1 as an unknown unit, now exits "
        "2 with a usage line, except `-h` and `--help`, which print the help (the next item); "
        "`run-tests --help` lists those flags; and the hook "
        "`guard-verification-evidence.sh` is registered and refuses writes to "
        f"`{constants.VERIFICATION_RECORDS_DIR_NAME}/`, because a script cannot read the configuration. "
        "Everything else is unchanged."
    ) in one_line(PAGE)
    assert "three things differ" not in PAGE
    assert "two things differ" not in PAGE


def test_the_page_says_what_computing_a_state_leaves_in_the_object_store() -> None:
    page = one_line(PAGE)
    limits = section(PAGE, "## Limits")

    assert "one loose blob for each modified or untracked, unignored file, once per distinct content" in page
    assert "`gc.pruneExpire`, two weeks by default" in page
    assert "blobs" in limits and "untracked" in limits
    assert "harmless" not in page
    assert "harmless" not in (state.__doc__ or "")


def test_the_page_says_what_exclude_leaves_out() -> None:
    sentence = "Untracked files and unstaged changes under these globs are left out of the key"
    staged = "A tracked path under a glob keeps its staged version in the key, so staging an edit changes the key."

    assert staged in one_line(PAGE)
    assert sentence in one_line(section(YAML_REFERENCE, YAML_HEADING))
    assert sentence in VERIFICATION_SCHEMA["definitions"]["exclude"]["description"]


def test_the_exit_3_entry_says_that_a_crash_of_the_callers_own_run_is_raised_again() -> None:
    entry = one_line(section(CLI_REFERENCE, CLI_HEADING))

    assert "this caller's run ended that way (a crash of this caller's own run is raised again instead)" in entry


def test_the_limits_say_what_kind_of_file_a_records_directory_is_trusted_to_hold() -> None:
    limits = one_line(section(PAGE, "## Limits"))

    assert "**Files in a records directory.**" in limits
    assert "does not check what kind of file each name is" in limits
    assert (
        "None of these can produce a pass, and they are files an agent could write, like the records themselves."
        in limits
    )


def test_the_reader_is_said_to_ignore_only_files_that_are_not_named_like_records() -> None:
    page = one_line(PAGE)

    assert "it ignores only a file whose name is not that of a record" in page
    assert "never skips a file" not in page


def test_the_extension_of_the_exit_code_contract_is_stated_once() -> None:
    sentence = "as `git-ops` does"

    assert sentence not in one_line(CLI_REFERENCE)
    assert sentence not in one_line(PAGE)
    assert "A command may add exit codes of its own, documented in its entry" in CLI_REFERENCE


def test_the_page_says_that_commands_read_the_null_device_for_input() -> None:
    assert (
        "The commands run with standard input connected to the null device, so a command that reads it sees end of "
        "input at once."
    ) in one_line(PAGE)


def test_the_yaml_reference_owns_each_key_and_the_page_only_links() -> None:
    configuration = section(PAGE, "## Configuration")

    assert "devbench-yaml-reference.md#" in configuration
    assert "sh -c" not in configuration
    assert "sh -c" in section(YAML_REFERENCE, YAML_HEADING)


def test_the_yaml_reference_table_has_a_row_for_every_key_of_the_schema_and_no_other() -> None:
    rows = table_rows(section(YAML_REFERENCE, YAML_HEADING))
    tiers = "|".join(constants.VERIFICATION_TIERS)
    definitions = VERIFICATION_SCHEMA["definitions"]
    shared = set(definitions["full_tier"]["properties"])
    fast_only = set(definitions["fast_tier"]["properties"]) - shared
    top_level = set(VERIFICATION_SCHEMA["properties"]) - {"tiers", "repos"}

    assert fast_only == {"select", "select_timeout_seconds"}
    assert set(rows) == (
        top_level
        | {f"tiers.<{tiers}>.{name}" for name in shared}
        | {f"tiers.{constants.VERIFICATION_TIER_FAST}.{name}" for name in fast_only}
        | {"repos.<org/repo>"}
    )


def test_the_defaults_and_the_minimum_in_the_pages_are_those_of_the_code_and_the_schema() -> None:
    defaults = VerificationConfig()
    rows = table_rows(section(YAML_REFERENCE, YAML_HEADING))
    tiers = "|".join(constants.VERIFICATION_TIERS)
    definitions = VERIFICATION_SCHEMA["definitions"]
    minimum = definitions["timeout_seconds"]["minimum"]
    select_property = definitions["fast_tier"]["properties"]["select_timeout_seconds"]
    select_minimum = select_property["minimum"]
    select_maximum = select_property["maximum"]
    select_row = rows[f"tiers.{constants.VERIFICATION_TIER_FAST}.select_timeout_seconds"]
    enabled = str(defaults.enabled).lower()

    assert rows["enabled"][2] == f"`{enabled}`"
    assert rows["key_files"][2] == f"`{list(defaults.key_files)}`".replace("'", "")
    assert rows["exclude"][2] == f"`{list(defaults.exclude)}`".replace("'", "")
    assert rows["escalate_paths"][2] == f"`{list(defaults.escalate_paths)}`".replace("'", "")
    share = VERIFICATION_SCHEMA["properties"]["suite_wait_warning_share"]
    canary = VERIFICATION_SCHEMA["properties"]["canary_every_n_units"]
    assert (defaults.suite_wait_warning_share, defaults.canary_every_n_units) == (None, None)
    assert (share["type"], share["exclusiveMinimum"], share["maximum"]) == ("number", 0, 1)
    assert (canary["type"], canary["minimum"]) == ("integer", 1)
    assert rows["suite_wait_warning_share"][1:3] == ["number above 0 and up to 1", "`none`"]
    assert rows["canary_every_n_units"][1:3] == [f"integer >= {canary['minimum']}", "`none`"]
    assert rows[f"tiers.<{tiers}>.timeout_seconds"][1] == f"integer >= {minimum}"
    assert (select_row[1], select_row[2]) == (
        f"integer {select_minimum} to {select_maximum}",
        f"`{constants.VERIFICATION_SELECT_TIMEOUT_DEFAULT_SECONDS}`",
    )
    assert f"Default: {constants.VERIFICATION_SELECT_TIMEOUT_DEFAULT_SECONDS}." in select_property["description"]
    assert (
        VerificationTierConfig(("true",)).select_timeout_seconds
        == constants.VERIFICATION_SELECT_TIMEOUT_DEFAULT_SECONDS
    )
    assert f"select_timeout_seconds: {constants.VERIFICATION_SELECT_TIMEOUT_DEFAULT_SECONDS}" in section(
        YAML_REFERENCE, YAML_HEADING
    )
    assert f"(default {constants.VERIFICATION_SELECT_TIMEOUT_DEFAULT_SECONDS})" in SAMPLE_CONFIG
    assert f"enabled: true                    # default {enabled};" in section(YAML_REFERENCE, YAML_HEADING)
    assert f"enabled: turn verification on (default {enabled})." in SAMPLE_CONFIG


def test_every_link_to_the_verification_page_and_to_the_new_entries_resolves() -> None:
    headings = {slug(line) for line in PAGE.splitlines() if line.startswith("#")}
    yaml_headings = {slug(line) for line in YAML_REFERENCE.splitlines() if line.startswith("#")}
    cli_headings = {slug(line) for line in CLI_REFERENCE.splitlines() if line.startswith("#")}
    linked = re.findall(
        r"verification\.md#([\w-]+)", YAML_REFERENCE + CLI_REFERENCE + ARCHITECTURE + PLUGIN_ARCHITECTURE
    )

    assert linked
    assert set(linked) <= headings
    assert set(re.findall(r"devbench-yaml-reference\.md#([\w-]+)", PAGE + CLI_REFERENCE)) <= yaml_headings
    assert set(re.findall(r"cli-reference\.md#([\w-]+)", PAGE + YAML_REFERENCE)) <= cli_headings
    assert set(re.findall(r"\]\(#([\w-]+)\)", PAGE)) <= headings


def reader_section() -> str:
    return section(PAGE, READER_HEADING)


def test_the_page_has_a_section_on_how_judges_read_a_record_that_the_contents_list_links() -> None:
    assert READER_HEADING in PAGE.splitlines()
    assert slug(READER_HEADING) == "how-judges-read-a-record"
    assert "- [How judges read a record](#how-judges-read-a-record)" in PAGE
    assert "(verification.md#how-judges-read-a-record)" in CLI_REFERENCE


def test_the_keys_the_page_gives_the_verification_object_are_the_keys_the_lookup_emits_in_order() -> None:
    emitted = lookup.unavailable(constants.VERIFICATION_TIER_FULL, "EX-1", constants.VERIFICATION_ERROR_RECORD)

    assert list(table_rows(reader_section())) == list(emitted)


def test_the_statuses_the_page_gives_are_the_results_and_the_two_the_lookup_adds() -> None:
    cell = table_rows(reader_section())["status"][1]

    assert set(re.findall(r"`(\w+)`", cell)) == {
        *constants.VERIFICATION_RESULTS,
        constants.VERIFICATION_STATUS_RUNNING,
        constants.VERIFICATION_STATUS_NONE,
    }
    assert re.findall(r"`(\w+)`", cell) == ["pass", "fail", "running", "aborted", "none"]


def test_the_page_gives_the_tier_the_request_and_the_two_error_phrases_of_the_object() -> None:
    rows = table_rows(reader_section())
    page = one_line(reader_section())
    request = constants.VERIFICATION_READ_REQUEST_TEMPLATE.format(unit_id="<unit-id>")

    assert rows["tier"][1] == f"`{constants.VERIFICATION_TIER_FULL}`."
    assert f"`{request}`" in rows["request"][1]
    assert f"`{constants.VERIFICATION_ERROR_CODE_STATE}`" in page
    assert f"`{constants.VERIFICATION_ERROR_RECORD}`" in page


def test_the_page_says_that_the_object_reaches_every_caller_of_read_unit_and_only_reads() -> None:
    page = one_line(reader_section())

    assert "`read-unit <id>` and `read-unit --strip-comments <id>` add a last key, `verification`" in page
    assert "advisory text for every caller of `read-unit`" in page
    assert "has no such key" not in page
    assert "never reports a record of the fast tier" in page
    assert (
        "starts no verification command and no selector, writes no record, lock, marker or log, and writes nothing to "
        "standard error"
    ) in page
    assert "`read-unit` exits 0 whatever it finds" in page


def test_the_page_says_that_run_tests_waits_and_adds_a_marker_to_the_unit() -> None:
    page = one_line(reader_section())

    assert "`run-tests` waits for the tier to end or for the wait bound" in page
    assert "30 minute" in page
    assert "`--no-cache` runs the tier again" in page
    assert "one [marker](#the-command-and-its-marker)" in page
    assert (
        "Every result a call returns appends one [marker](#the-command-and-its-marker) (not an exit 4 and not a "
        "refusal); the executor sees it on its next `read-unit <id>`"
    ) in page
    assert "Every call appends one marker" not in page
    assert f"{constants.VERIFICATION_WAIT_GRACE_SECONDS} seconds" not in PAGE


def script_verbs() -> list[str]:
    """The write-shaped verbs the guard script names: its loop, then the three verbs with a flag of their own."""
    script = GUARD_SCRIPT.read_text(encoding="utf-8")
    (words,) = re.findall(r"^\s*for WRITER in (.+); do$", script, re.MULTILINE)
    flagged = [
        label
        for label, shape in (("dd of=", "dd[[:space:]]"), ("sed -i", "sed[[:space:]]"), ("perl -i", "perl[[:space:]]"))
        if f"${{COMMAND_START}}{shape}" in script
    ]
    return [*words.split(), *flagged]


def bullet(text: str, start: str) -> str:
    """The one bullet of ``text`` that begins with ``start``, its continuation lines joined into one line."""
    lines = text.splitlines()
    (first,) = [index for index, line in enumerate(lines) if line.startswith(start)]
    last = next((index for index in range(first + 1, len(lines)) if not lines[index].startswith("  ")), len(lines))
    return one_line("\n".join(lines[first:last]))


def test_the_verbs_the_page_says_the_guard_denies_are_the_verbs_of_the_script() -> None:
    line = bullet(reader_section(), "- the `Bash` tool")

    named = re.findall(r"`([^`]+)`", line.split("these verbs with an argument that names it:")[1])

    assert named == script_verbs()
    assert GUARD_SCRIPT.name in reader_section()
    assert f"`{constants.VERIFICATION_RECORDS_DIR_NAME}/`" in reader_section()


def test_the_page_says_how_the_guard_ends_what_it_does_not_cover_and_that_there_is_no_override() -> None:
    page = one_line(reader_section())

    assert "There is no override: no role and no variable lifts it." in page
    assert "registered whether the feature is on or off" in page
    assert "A corrupt record is repaired by the operator in a terminal outside the agent session" in page
    assert "only mentions the directory is changed with the Edit or Write tool on that file" in page
    assert "`NotebookEdit`" in page
    assert constants.VERIFICATION_AUDIT_CLAUSE not in PAGE


# What the guard does not recognise, as the page words it. Each class was run once against the script and exited 0.
NOT_RECOGNISED_CLASSES = [
    "`sudo`",
    "`env`",
    "`command`",
    "`exec`",
    "`time`",
    "`nice`",
    "`nohup`",
    "a `NAME=value` assignment",
    "`!`",
    "`{`",
    "`then`",
    "`do`",
    "a quoted or escaped verb",
    "`sh -c`",
    "`eval`",
    "`find -exec`",
    "`find -delete`",
    "`xargs`",
    "`python -c`",
    "`node -e`",
    "`rsync`",
    "a glob",
    "a name split by quotes or a backslash",
    "a shell variable",
    "`rm -r .devbench`",
    "`mv .devbench ...`",
    "the `NotebookEdit` tool is not hooked",
]


def not_recognised_sentence() -> str:
    """The sentence of the guard section that lists what the guard does not recognise."""
    (sentence,) = re.findall(r"(A command that writes through a wrapper.*?is not hooked\.)", one_line(reader_section()))
    return sentence


def test_the_page_lists_the_classes_of_command_the_guard_does_not_recognise_as_one_sentence() -> None:
    sentence = not_recognised_sentence()

    assert sentence.startswith("A command that writes through a wrapper or keyword before the verb (")
    assert "is not recognised, and the `NotebookEdit` tool is not hooked." in sentence
    assert (
        "or a command that does not contain the directory name (`rm -r .devbench`, `mv .devbench ...`) is not "
        "recognised"
    ) in sentence


@pytest.mark.parametrize("name", NOT_RECOGNISED_CLASSES)
def test_the_page_names_each_class_of_command_the_guard_does_not_recognise(name: str) -> None:
    assert name in not_recognised_sentence()


# What the guard denies although the command does not write a record. The corpus of the guard has a denied row for each.
ACCEPTED_FALSE_POSITIVES = {
    "a-cp-of-a-record": "`cp` with a file of the directory as its source",
    "a-verb-at-the-start-of-a-line-of-a-message": (
        "a commit message or a here-document with a line that starts with one of the verbs and names the directory"
    ),
    "an-arrow-or-a-greater-than-sign-in-text": "a `>` or an arrow (`->`) in text before the directory name",
    "a-sed-i-on-a-document-that-names-the-directory": ("`sed -i` on a file whose name contains the directory name"),
}


@pytest.mark.parametrize("sentence", ACCEPTED_FALSE_POSITIVES.values(), ids=list(ACCEPTED_FALSE_POSITIVES))
def test_the_page_names_each_command_the_guard_denies_although_it_writes_no_record(sentence: str) -> None:
    assert sentence in one_line(reader_section())


def test_the_page_says_the_write_and_edit_paths_are_compared_without_regard_to_case() -> None:
    assert "(compared without regard to case)" in one_line(reader_section())


def test_the_page_says_when_a_command_runs_inside_the_directory_and_what_it_may_do_there() -> None:
    page = one_line(reader_section())

    assert (
        "A command that runs inside the directory is denied for any of those verbs, with any arguments, and for any "
        "redirect except one to `/dev/null` and a duplication of a descriptor such as `2>&1`."
    ) in page
    assert (
        "It runs inside the directory when the working directory the hook is given lies in it, or when the command "
        "has a `cd` or a `pushd` whose arguments name it, at the start of the command or after `;`, `&`, a bar, a "
        "backtick or `(`."
    ) in page
    assert (
        "A later `cd` to another directory in the same command does not undo that: the hook reads the text of the "
        "command, not the order its parts run in, so a command that enters the directory and later writes elsewhere "
        "is denied."
    ) in page


def test_the_page_says_that_a_redirect_with_a_bar_and_a_line_continuation_are_read() -> None:
    page = one_line(reader_section())

    assert "a `>`, `>>` or `>|` redirect to it" in page
    assert "A backslash at the end of a line is removed with the line break, as the shell does" in page


def test_the_page_gives_the_length_bound_that_the_script_holds() -> None:
    (bound,) = re.findall(r"^MAX_COMMAND_LENGTH=(\d+)$", GUARD_SCRIPT.read_text(encoding="utf-8"), re.MULTILINE)
    spaced = f"{int(bound):,}".replace(",", " ")

    assert (
        f"A command longer than {spaced} characters that names the directory, or runs inside it, is denied unread"
    ) in one_line(reader_section())
    assert "A command that neither names the directory nor runs inside it is never measured." in one_line(
        reader_section()
    )


def test_the_page_says_how_a_running_status_is_read() -> None:
    assert (
        "A `running` status is read by trying the key's lock for sharing, without waiting and without creating it, "
        "and is not a promise: the run can end a moment later."
    ) in one_line(reader_section())
    assert "A `running` status is read without taking the lock" not in PAGE


def test_the_page_says_who_clears_a_corrupt_record_and_that_the_guard_refuses_it_inside_a_session() -> None:
    records = one_line(section(PAGE, "## Records"))

    assert (
        "by the operator in a terminal outside the agent session; [the guard](#the-write-guard) refuses it inside one"
    ) in records
    assert "devbench never deletes a record" in records


def test_the_read_unit_docstring_shows_the_verification_object_as_an_optional_last_key() -> None:
    docstring = inspect.getdoc(cli.cmd_read_unit) or ""

    assert (
        '      "content": "<full work unit markdown>",\n'
        '      "verification": {...},\n'
        '      "guidance": ["...", "...", "..."]\n'
        "    }"
    ) in docstring
    assert "The ``verification`` and ``guidance`` keys are optional last keys" in one_line(docstring)
    assert 'the optional key ``"verification": {...}`` reports the full-tier record' in one_line(docstring)
    assert "Without ``--strip-comments``, and when a ``fast`` tier is declared" in one_line(docstring)


def test_the_limits_name_read_unit_among_the_calls_that_can_wait_for_a_file() -> None:
    limits = one_line(section(PAGE, "## Limits"))

    assert "(`read-unit` can wait" in limits.split("**Files in a records directory.**")[1].split("- **")[0]


def test_the_run_tests_entry_has_the_usage_the_flags_of_the_parser_and_links_the_block_and_the_exits() -> None:
    entry = section(CLI_REFERENCE, RUN_TESTS_HEADING)
    parsed = set(re.findall(r'"(--[a-z-]+)"', inspect.getsource(cli._parse_verification_argv)))
    tiers = "|".join(constants.VERIFICATION_TIERS)

    assert f"uv run devbench run-tests <id> [--tier {tiers}] [--no-cache]" in entry
    assert set(re.findall(FLAG, entry)) == set(re.findall(FLAG, cli._COMMANDS["run-tests"][2])) == parsed
    assert f"[--tier {tiers}] [--no-cache]" in cli._COMMANDS["run-tests"][2]
    assert "(#run-verification)" in entry
    assert "(verification.md#how-judges-read-a-record)" in entry
    assert "waits for the tier to end or for the wait bound" in one_line(entry)
    assert "- **" not in entry


def test_the_run_tests_entry_says_what_it_runs_when_verification_is_on_and_when_it_is_off() -> None:
    entry = one_line(section(CLI_REFERENCE, RUN_TESTS_HEADING))

    assert "never runs `make test` or bare `pytest`" in entry
    assert "appends the marker `run-verification` appends" in entry
    assert "appends one marker to the unit" not in entry
    assert ("(with no argument at all the shared argument count check answers with exit 1 first)") in entry
    assert "`--tier` defaults to `full`" in entry
    assert "accepted and ignored" in entry
    assert "`make test` target when present, else bare `pytest`" in entry


def test_the_read_unit_entry_says_both_forms_add_the_object_and_the_plain_form_adds_the_guidance() -> None:
    entry = one_line(section(CLI_REFERENCE, READ_UNIT_HEADING))

    assert "both forms also add a last key, `verification`," in entry
    assert "read-only report" in entry
    assert "for every caller" in entry
    assert "The plain form adds one more key after it, `guidance`," in entry
    assert "(verification.md#how-judges-read-a-record)" in entry
    assert "(verification.md#the-fast-tier)" in entry
    assert not any(key in entry for key in ("duration_seconds", "cached"))


def test_the_exit_code_sentence_names_the_commands_that_add_exit_codes_of_their_own() -> None:
    assert (
        "A command may add exit codes of its own, documented in its entry (`git-ops`, [`run-tests`](#run-tests) and "
        "[`run-verification`](#run-verification) do)."
    ) in one_line(CLI_REFERENCE)


def registered_scripts(matcher: str) -> list[str]:
    hooks = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    (block,) = [block for block in hooks if block["matcher"] == matcher]
    return [Path(hook["command"].split()[-1]).name for hook in block["hooks"]]


@pytest.mark.parametrize("matcher", ["Bash", "Write", "Edit"])
def test_the_hooks_table_of_the_architecture_page_lists_the_scripts_hooks_json_registers_in_order(matcher: str) -> None:
    (row,) = [line for line in ARCHITECTURE.splitlines() if line.startswith(f"| `PreToolUse` | `{matcher}` |")]
    scripts_cell = [cell.strip() for cell in row.split("|")][3]

    assert re.findall(r"`([\w-]+\.sh)`", scripts_cell) == registered_scripts(matcher)


def test_the_architecture_page_has_one_short_subsection_on_the_guard_that_links_the_page() -> None:
    subsection = section(ARCHITECTURE, "### Verification records write-guard")

    assert GUARD_SCRIPT.name in subsection
    assert "(verification.md#how-judges-read-a-record)" in subsection
    assert len(subsection.splitlines()) <= 6
    assert constants.VERIFICATION_AUDIT_CLAUSE not in ARCHITECTURE


def test_the_plugin_architecture_page_shows_the_script_in_its_tree_and_the_hooks_it_registers() -> None:
    excerpt = re.search(r"```json\n(\{\n  \"hooks\".*?)```", PLUGIN_ARCHITECTURE, re.DOTALL)
    assert excerpt is not None
    shown = json.loads(excerpt[1])["hooks"]["PreToolUse"]

    assert GUARD_SCRIPT.name in PLUGIN_ARCHITECTURE.split("## Agent Definition Pattern")[0]
    for matcher in ("Bash", "Write", "Edit"):
        (block,) = [block for block in shown if block["matcher"] == matcher]
        assert [Path(hook["command"].split()[-1]).name for hook in block["hooks"]] == registered_scripts(matcher)


def test_the_tool_table_of_the_plugin_architecture_page_has_the_flags_of_read_unit_and_run_tests() -> None:
    lines = PLUGIN_ARCHITECTURE.splitlines()
    tiers = "\\|".join(constants.VERIFICATION_TIERS)

    assert len([line for line in lines if line.startswith("| `devbench read-unit [--strip-comments] <id>` |")]) == 1
    assert (
        len([line for line in lines if line.startswith(f"| `devbench run-tests <id> [--tier {tiers}] [--no-cache]` |")])
        == 1
    )
    assert not [
        line for line in lines if line.startswith(("| `devbench read-unit <id>` |", "| `devbench run-tests <id>` |"))
    ]


def commit_section() -> str:
    return section(PAGE, COMMIT_HEADING)


def test_the_page_has_a_section_before_every_commit_that_the_contents_list_links() -> None:
    assert COMMIT_HEADING in PAGE.splitlines()
    assert slug(COMMIT_HEADING) == "before-every-commit"
    assert "- [Before every commit](#before-every-commit)" in PAGE
    contents = PAGE.splitlines()
    assert contents.index("- [The fast tier](#the-fast-tier)") + 1 == contents.index(
        "- [Before every commit](#before-every-commit)"
    )


def test_the_tag_and_the_eight_phrases_the_page_gives_are_the_constants() -> None:
    text = commit_section()

    assert f"`{constants.VERIFICATION_REFUSED_TAG}`" in text
    rows = table_rows(text)
    assert list(rows) == list(constants.VERIFICATION_REFUSAL_PHRASES)
    assert {reason: cells[1] for reason, cells in rows.items()} == constants.VERIFICATION_REFUSAL_PHRASES


def test_the_page_names_the_three_commits_made_outside_the_two_commit_methods() -> None:
    text = one_line(commit_section())

    assert (
        "Three commits do not go through them: the orphan cleanup chore commit, the fixup commit and the autosquash "
        "of the secret fold, and the commit of the parent submodule pointer."
    ) in text
    assert "In deferred mode the check of the branch head at `git-ops-finalize` covers them" in text
    assert "in standard mode the next `commit_and_push` of the unit checks the tree that results" in text


def test_the_page_states_the_unit_label_and_that_no_marker_is_written_and_that_a_staged_edit_moves_the_key() -> None:
    text = one_line(commit_section())

    assert f"Every request of the check carries the unit label `{constants.VERIFICATION_COMMIT_CHECK_UNIT_ID}`" in text
    assert f"The check prints nothing and writes no `[{constants.VERIFICATION_MARKER_TAG}]` marker" in text
    assert (
        "staging an edit of a tracked path under an `exclude` glob changes the key, so the commit costs one fresh run"
        in text
    )


def test_the_limits_name_the_shared_checkout_refusal_and_the_order_of_the_check_and_the_staged_scan() -> None:
    limits = one_line(section(PAGE, "## Limits"))

    assert "**Shared checkout.**" in limits
    assert "While another unit's edits are modified but not staged, this unit's commit is refused" in limits
    assert "**Order of the checks.**" in limits
    assert (
        "The check runs before the staged secret scan, "
        "so the full tier runs on staged content that the scan has not seen"
    ) in limits
    assert "A secret finding there makes a new tree, a new key and one more run" in limits
    assert "**A hook that changes the index.**" in limits


def test_the_git_ops_entries_of_the_cli_reference_and_the_modes_page_link_the_section() -> None:
    for heading in ("### `git-ops`", "### `git-ops-finalize`"):
        assert f"({COMMIT_ANCHOR})" in section(CLI_REFERENCE, heading)
    modes = section(MODES, MODES_HEADING)
    assert f"({COMMIT_ANCHOR})" in modes
    lines = MODES.splitlines()
    assert lines.index(MODES_HEADING) < lines.index(MODES_NEXT_HEADING)
    assert [
        line for line in lines[lines.index(MODES_HEADING) : lines.index(MODES_NEXT_HEADING)] if line.startswith("## ")
    ] == [MODES_HEADING]
    assert f"({COMMIT_ANCHOR})" in ARCHITECTURE


def test_the_faq_entry_names_the_tag_and_the_remedies() -> None:
    entry = one_line(section(FAQ, FAQ_HEADING))

    assert constants.VERIFICATION_REFUSED_TAG in entry
    assert f"({COMMIT_ANCHOR})" in entry
    for remedy in (
        "Remove the paths, ignore them in the repository's local exclude file",
        "staging one by hand does not help",
        "run-verification <unit-id> --tier full --no-cache",
        "the unit is blocked for an operator",
        "`devbench set-status <id> in-queue`",
    ):
        assert remedy in entry


def test_the_faq_entry_says_what_a_refusal_carries_and_that_a_unit_commit_stages_only_its_manifest() -> None:
    entry = one_line(section(FAQ, FAQ_HEADING))

    assert (
        "carries the facts that apply to it: the key, the result and log of a failed or aborted record, "
        "or the paths that differ"
    ) in entry
    assert "names the key, the result and the log" not in entry
    assert "A unit commit stages only the paths of its Changes Manifest" in entry
    assert "an edit of `.gitignore` is itself an unstaged path" in entry
    assert "An aborted record is never served again, so the next call runs the tier" in entry
    assert entry.endswith(
        "When the cause is fixed, run `devbench set-status <id> in-queue` to re-queue the unit; "
        "the orchestrator runs it again."
    )


def test_the_enabled_row_and_the_sample_config_say_that_the_commit_is_checked_and_link_the_section() -> None:
    row = table_rows(section(YAML_REFERENCE, YAML_HEADING))["enabled"][3]

    assert "git-ops` and `git-ops-finalize` also require a passing `full` tier record for the tree they commit" in row
    assert f"({COMMIT_ANCHOR})" in row
    assert "#   enabled: turn verification on (default false)." in SAMPLE_CONFIG
    assert "also requires a passing full tier record before each commit: see docs/verification.md." in SAMPLE_CONFIG


def test_the_links_to_the_new_section_and_between_the_pages_it_touches_resolve() -> None:
    headings = {slug(line) for line in PAGE.splitlines() if line.startswith("#")}
    modes_headings = {slug(line) for line in MODES.splitlines() if line.startswith("#")}
    faq_headings = {slug(line) for line in FAQ.splitlines() if line.startswith("#")}

    assert (
        set(re.findall(r"verification\.md#([\w-]+)", MODES + FAQ + CLI_REFERENCE + ARCHITECTURE + YAML_REFERENCE))
        <= headings
    )
    assert set(re.findall(r"git-ops-modes\.md#([\w-]+)", PAGE + FAQ)) <= modes_headings
    assert set(re.findall(r"faq\.md#([\w-]+)", PAGE + MODES)) <= faq_headings
    assert set(re.findall(r"\]\(#([\w-]+)\)", commit_section())) <= headings


def test_the_opening_of_the_page_still_lists_six_differences_and_the_check_is_not_one_of_them() -> None:
    opening = PAGE.split("- [Configuration](#configuration)")[0]

    assert "six things differ" in opening
    assert "commit" not in opening
    assert "check" not in opening


def test_the_rows_for_state_unstaged_and_aborted_say_what_the_code_does() -> None:
    rows = table_rows(commit_section())

    assert rows["state"][2] == (
        "git failed, the index has unmerged paths, or a key file is not a regular file or cannot be read."
    )
    assert rows["unstaged"][2].startswith(
        "The staged tree is not the worktree tree: a unit commit stages only the paths of its Changes Manifest"
    )
    assert rows["aborted"][2] == "The attempt ended `aborted`, for one of the reasons in [the records table](#records)."


def test_the_page_says_what_the_check_does_at_finalize_what_it_trusts_and_where_its_handler_lives() -> None:
    text = one_line(commit_section())

    assert (
        "At `git-ops-finalize` the check also runs when nothing is left to commit, on the head that the push would "
        "upload."
    ) in text
    assert (
        "a record forged well-formed is accepted ([Audit evidence, not tamper-proof](#audit-evidence-not-tamper-proof))"
    ) in text
    assert (
        "It installs a handler for SIGINT and SIGTERM around the record step only, and only in the main thread." in text
    )
    assert (
        "the log of the orchestrator, which the command also writes to standard error, holds the exception text of a "
        "`request`, `state` or `record` refusal, as one escaped line"
    ) in text


def test_the_limits_name_a_command_of_the_tier_that_changes_the_index() -> None:
    limits = one_line(section(PAGE, "## Limits"))

    assert "**A command of the tier that changes the index.**" in limits
    assert "The check does not take the staged tree again." in limits
    assert limits.index("**A hook that changes the index.**") < limits.index(
        "**A command of the tier that changes the index.**"
    )


def test_the_cli_reference_does_not_say_that_every_refusal_names_a_key_a_result_and_a_log() -> None:
    entry = one_line(section(CLI_REFERENCE, "### `git-ops`"))

    assert "naming the key, the result and the log" not in entry
    assert "and nothing is committed or pushed" in entry


def fast_section() -> str:
    return section(PAGE, FAST_HEADING)


def test_the_page_has_a_fast_tier_section_that_the_contents_list_links_after_the_reader() -> None:
    lines = PAGE.splitlines()

    assert FAST_HEADING in lines
    assert slug(FAST_HEADING) == "the-fast-tier"
    assert "- [The fast tier](#the-fast-tier)" in lines
    assert lines.index(READER_HEADING) < lines.index(FAST_HEADING) < lines.index(COMMIT_HEADING)
    assert lines.index("- [How judges read a record](#how-judges-read-a-record)") < lines.index(
        "- [The fast tier](#the-fast-tier)"
    )
    assert lines.index("- [The fast tier](#the-fast-tier)") < lines.index(
        "- [Before every commit](#before-every-commit)"
    )
    assert PAGE.count(FAST_HEADING) == 1


def test_the_pages_that_describe_the_fast_tier_link_its_section() -> None:
    link = "verification.md#the-fast-tier"
    sections = {
        "yaml": section(YAML_REFERENCE, YAML_HEADING),
        "run-tests": section(CLI_REFERENCE, RUN_TESTS_HEADING),
        "run-verification": section(CLI_REFERENCE, CLI_HEADING),
        "read-unit": section(CLI_REFERENCE, READ_UNIT_HEADING),
    }

    assert {name: link in text for name, text in sections.items()} == dict.fromkeys(sections, True)
    assert "(#the-fast-tier)" in section(PAGE, "### The `verification` object of `read-unit`")


def test_the_reasons_the_page_gives_are_the_reasons_the_code_uses_in_order_with_the_tier_that_ran() -> None:
    rows = table_rows(fast_section().split("The reasons:")[1])
    not_failures = [
        constants.VERIFICATION_REASON_SELECTED,
        constants.VERIFICATION_REASON_UNSELECTED,
        constants.VERIFICATION_REASON_ESCALATION,
    ]

    assert list(rows) == [*not_failures, *constants.VERIFICATION_FALLBACK_REASONS]
    assert len(constants.VERIFICATION_FALLBACK_REASONS) == 8
    fast, full = (f"`{tier}`" for tier in (constants.VERIFICATION_TIER_FAST, constants.VERIFICATION_TIER_FULL))
    assert {reason: cells[2] for reason, cells in rows.items()} == {
        reason: fast if reason in not_failures[:2] else full for reason in rows
    }


def test_the_log_line_the_block_lines_and_the_cap_in_the_page_are_the_constants() -> None:
    text = one_line(fast_section())
    line = constants.VERIFICATION_FALLBACK_LOG_FORMAT % (
        constants.VERIFICATION_FALLBACK_TAG,
        "<unit-id>",
        "<org/repo>",
        "<reason>",
    )

    assert f"`{line}`" in text
    assert f"`{constants.VERIFICATION_SELECTED_PLACEHOLDER}` is the one token that devbench knows" in text
    assert f"at most {constants.VERIFICATION_SELECT_OUTPUT_MAX_BYTES} bytes of its output are read" in text
    assert f"is longer than {constants.VERIFICATION_SELECT_OUTPUT_MAX_BYTES} bytes" in text
    assert "`tier_requested: fast`, `reason: <reason>` and, for a fallback only, `fallback: <reason>`" in text
    assert "`select_timeout_seconds`" in text
    assert str(constants.VERIFICATION_SELECT_TIMEOUT_DEFAULT_SECONDS) not in text


def test_the_three_guidance_sentences_in_the_page_are_the_constants() -> None:
    items = re.findall(r"^\d\. `(.+)`$", fast_section().split("What the executor is told.")[1], re.MULTILINE)

    assert items == [
        constants.VERIFICATION_GUIDANCE_FAST_TEMPLATE.format(unit_id="<unit-id>"),
        constants.VERIFICATION_GUIDANCE_FEEDBACK_ONLY,
        constants.VERIFICATION_GUIDANCE_NO_RAW_RUNS,
    ]
    text = one_line(fast_section())
    assert "no agent prompt, skill or hook file carries this" in text
    assert "not the form with `--strip-comments`" in text


def test_the_key_names_the_page_gives_a_selected_request_are_the_names_the_key_adds() -> None:
    key_list = section(PAGE, "## Code state and key").split("The key is the SHA-256")[1].split("Not in the key")[0]
    added = one_line(key_list.split("only for a fast request whose selector ran:")[1])
    row = next(line for line in PAGE.splitlines() if line.startswith("| `key_components` |"))

    assert re.findall(r"`([a-z_]+)`, the SHA-256", added) == ["select", "selected"]
    assert f"`key_version`, which is {constants.VERIFICATION_KEY_VERSION};" in key_list
    assert "made under version 1 no longer matches" in one_line(key_list)
    assert {"select_sha256", "selected_sha256"} <= set(re.findall(r"`([a-z_0-9]+)`", row))


def policy_table_rows() -> list[tuple[list[str | None], list[bool], str, str]]:
    """The policy table of the page as (task types, production-row cases, commands that run, selector)."""
    rows = []
    for line in fast_section().splitlines():
        cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", line)[1:-1]] if line.startswith("| ") else []
        if len(cells) != 4 or cells[0] in ("Task type", "Reason") or set(cells[0]) <= {"-"}:
            continue
        if cells[0].startswith("none declared"):
            types: list[str | None] = [None, "not-a-task-type"]
        else:
            types = re.findall(r"`([a-z-]+)`", cells[0])
        cases = {"none": [False], "at least one": [True], "any": [False, True]}[cells[1]]
        rows.append((types, cases, cells[2], cells[3]))
    return rows


def test_the_policy_table_in_the_page_is_what_the_policy_decides_for_every_task_type_and_both_manifest_cases() -> None:
    declared = [policy.FastCommand("plain", False), policy.FastCommand("selected {selected}", True)]
    rows = policy_table_rows()

    assert {task_type for types, *_ in rows for task_type in types if task_type in constants.VALID_TASK_TYPES} == set(
        constants.VALID_TASK_TYPES
    )
    assert len(rows) == 6
    for types, cases, runs, selector in rows:
        for task_type in types:
            for production_rows in cases:
                decision = policy.decide(task_type, production_rows, declared)
                if runs == "all":
                    assert decision.commands == tuple(declared)
                elif runs == "those without the placeholder":
                    assert decision.commands == (declared[0],)
                else:
                    assert runs == f"as `{constants.DEFAULT_TASK_TYPE}`"
                    assert decision == policy.decide(constants.DEFAULT_TASK_TYPE, production_rows, declared)
                assert decision.selection is (selector == "runs")


def test_the_six_differences_of_the_opening_stay_six_and_none_of_them_is_the_fast_tier() -> None:
    opening = PAGE.split("- [Configuration](#configuration)")[0]

    assert "six things differ" in opening
    for word in ("select", "escalate", "guidance", "placeholder", constants.VERIFICATION_SELECTED_PLACEHOLDER):
        assert word not in opening
    assert "With the feature off, or off for the repository, none of this applies" in one_line(fast_section())


def test_the_commit_section_says_a_fast_pass_does_not_count_and_the_record_row_names_the_tripwire() -> None:
    commit = one_line(commit_section())

    assert "A pass of the `fast` tier for the same tree is under another key and does not count" in commit
    assert "is labelled with a tier other than `full`" in table_rows(commit_section())["record"][2]


FIGURES_HEADING = "## Figures and the listing"
CANARY_HEADING = "## The canary"
LISTING_HEADING = "### `verification-runs`"
BOTH_PAGES = (PAGE, CLI_REFERENCE)


def label(text: str) -> str:
    return f"{text:<{constants.VERIFICATION_REPORT_LABEL_WIDTH}}"


def report_example() -> list[str]:
    """The example of the report in the pages, built from the templates with the example's numbers."""
    totals = constants.VERIFICATION_REPORT_TOTALS_TEMPLATE.format(
        runs=12,
        hits=31,
        answered=43,
        rate=constants.VERIFICATION_REPORT_RATE_TEMPLATE.format(percent=72),
        saved=184.5,
        disagreements=1,
        unreadable="",
    )
    entries = [
        constants.VERIFICATION_REPORT_WARNING_ENTRY_TEMPLATE.format(
            unit_id=unit, share_percent=share, elapsed_minutes=elapsed, limit_percent=50.0
        )
        for unit, share, elapsed in (("E1-F1-S1-T2", 62.5, 40.0), ("E1-F2-S1-T1", 80.0, 12.5))
    ]
    unit = constants.VERIFICATION_REPORT_PANEL_UNIT_TEMPLATE.format(
        unit_id="E1-F1-S1-T2",
        runs=3,
        hits=5,
        answered=8,
        rate=constants.VERIFICATION_REPORT_RATE_TEMPLATE.format(percent=62),
        wait=25.0,
        saved=12.5,
    )
    commit = constants.VERIFICATION_REPORT_PANEL_COMMIT_TEMPLATE.format(
        label=constants.VERIFICATION_COMMIT_CHECK_UNIT_ID, runs=2
    )
    return [
        label(constants.VERIFICATION_REPORT_TOTALS_LABEL) + totals,
        label(constants.VERIFICATION_REPORT_WARNING_LABEL) + "; ".join(entries),
        constants.VERIFICATION_REPORT_PANEL_HEADING,
        unit,
        commit,
    ]


EXAMPLE_KEY = "7f3a7f3a7f3a"  # low entropy on purpose: the pages show a key that a scanner must not take for a secret


def listing_example() -> list[str]:
    ran = constants.VERIFICATION_LISTING_LINE_TEMPLATE.format(
        when=datetime(2026, 12, 29, 10, 5, tzinfo=UTC).strftime(constants.VERIFICATION_LISTING_TIME_FORMAT),
        provenance=constants.VERIFICATION_PROVENANCE_RAN,
        tier="full",
        result="pass",
        key=EXAMPLE_KEY,
        sequence=f"{1:0{constants.VERIFICATION_SEQUENCE_WIDTH}d}",
        duration=412.8,
        abort_reason=constants.VERIFICATION_LISTING_NONE,
        disagreement="false",
        unit='"E1-F1-S1-T2"',
        repo='"org/repo"',
    )
    cached = constants.VERIFICATION_LISTING_LINE_TEMPLATE.format(
        when=datetime(2026, 12, 29, 10, 31, tzinfo=UTC).strftime(constants.VERIFICATION_LISTING_TIME_FORMAT),
        provenance=constants.VERIFICATION_PROVENANCE_CACHED,
        tier="full",
        result="pass",
        key=EXAMPLE_KEY,
        sequence=constants.VERIFICATION_LISTING_NONE,
        duration=412.8,
        abort_reason=constants.VERIFICATION_LISTING_NONE,
        disagreement=constants.VERIFICATION_LISTING_NONE,
        unit='"E1-F1-S1-T3"',
        repo='"org/repo"',
    )
    return [ran, cached]


def test_the_two_new_sections_exist_and_the_contents_list_links_them_after_the_commit_section() -> None:
    contents = [line for line in PAGE.splitlines() if line.startswith("- [")]
    headings = [line for line in PAGE.splitlines() if line.startswith("## ")]

    assert FIGURES_HEADING in headings and CANARY_HEADING in headings
    assert [slug(FIGURES_HEADING), slug(CANARY_HEADING)] == ["figures-and-the-listing", "the-canary"]
    assert "- [Figures and the listing](#figures-and-the-listing)" in contents
    assert "- [The canary](#the-canary)" in contents
    assert contents.index("- [Figures and the listing](#figures-and-the-listing)") == (
        contents.index("- [Before every commit](#before-every-commit)") + 1
    )
    audit_item = "- [Audit evidence, not tamper-proof](#audit-evidence-not-tamper-proof)"
    assert contents.index("- [The canary](#the-canary)") == contents.index(audit_item) - 1
    assert headings.index(FIGURES_HEADING) == headings.index(COMMIT_HEADING) + 1
    assert headings.index(CANARY_HEADING) == headings.index(FIGURES_HEADING) + 1


def test_the_commit_section_links_the_canary_in_one_sentence_after_the_numbered_list() -> None:
    commit = one_line(commit_section())

    assert (
        "With `canary_every_n_units` set, one check in N runs the full tier again before it decides; "
        "see [The canary](#the-canary)."
    ) in commit
    assert commit.index("([how long a caller waits]") < commit.index("see [The canary](#the-canary)")
    assert commit.index("see [The canary](#the-canary)") < commit.index("At `git-ops-finalize` the check also runs")


def test_the_report_rows_and_the_panel_in_the_pages_are_the_templates() -> None:
    for text in BOTH_PAGES:
        for example in report_example():
            assert example in text
    assert constants.VERIFICATION_REPORT_LABEL_WIDTH == 26
    assert constants.VERIFICATION_REPORT_UNREADABLE_TEMPLATE.format(count="<n>") in PAGE


def test_the_listing_lines_in_the_pages_are_the_template_with_the_provenance_words_of_the_constants() -> None:
    assert (
        constants.VERIFICATION_PROVENANCE_RAN,
        constants.VERIFICATION_PROVENANCE_CACHED,
        constants.VERIFICATION_PROVENANCE_ABORTED,
    ) == ("ran", "cached", "aborted")
    for text in BOTH_PAGES:
        for line in listing_example():
            assert line in text
    figures = one_line(section(PAGE, FIGURES_HEADING))
    for word in ("ran", "aborted", "cached"):
        assert f"`{word}`" in figures
    assert constants.VERIFICATION_UNREADABLE_WARNING_TEMPLATE.format(count="<n>") in PAGE
    assert constants.VERIFICATION_UNREADABLE_WARNING_TEMPLATE.format(count="<n>") in CLI_REFERENCE


def test_the_listing_entry_has_the_usage_the_flags_of_the_parser_and_the_exit_codes_of_the_constants() -> None:
    entry = section(CLI_REFERENCE, LISTING_HEADING)
    usage = constants.VERIFICATION_LISTING_USAGE.removeprefix("usage: ")
    documented = {int(code): text for code, text in re.findall(r"^- \*\*(\d)\*\* -- (.*)$", entry, re.MULTILINE)}
    parsed = set(re.findall(r'"(--[a-z-]+)"', inspect.getsource(cli._parse_verification_runs_argv)))

    assert f"uv run devbench {usage}" in entry
    assert usage in cli._COMMANDS["verification-runs"][2].splitlines()[0]
    assert set(re.findall(FLAG, entry)) == parsed == {"--repo", "--unit"}
    assert sorted(documented) == [
        constants.VERIFICATION_EXIT_PASS,
        constants.VERIFICATION_EXIT_FAIL,
        constants.VERIFICATION_EXIT_USAGE,
    ]
    assert f"`ERROR: {constants.VERIFICATION_NOT_ENABLED_ANYWHERE}`" in documented[constants.VERIFICATION_EXIT_FAIL]
    assert (
        f"`ERROR: {constants.VERIFICATION_NOT_ENABLED_TEMPLATE.format(repo='<repo>')}`"
        in documented[constants.VERIFICATION_EXIT_FAIL]
    )
    assert "(verification.md#figures-and-the-listing)" in entry
    assert "--repo" not in section(CLI_REFERENCE, CLI_HEADING)
    assert "--unit" not in section(CLI_REFERENCE, CLI_HEADING)


def test_the_run_verification_entry_and_the_report_entry_say_when_the_warning_and_the_rows_appear() -> None:
    entry = one_line(section(CLI_REFERENCE, CLI_HEADING))
    report = one_line(section(CLI_REFERENCE, "### `report`"))
    warning = constants.VERIFICATION_BUDGET_WARNING_TEMPLATE.format(
        unit_id="E1-F1-S1-T2", share_percent=62.5, wait_minutes=25.0, elapsed_minutes=40.0, limit_percent=50.0
    )

    assert "The line, with example numbers:" in entry
    assert warning in section(CLI_REFERENCE, CLI_HEADING).splitlines()
    assert "With `suite_wait_warning_share` set, it prints one `warning:` line before the log tail" in entry
    assert "(verification.md#figures-and-the-listing)" in entry
    assert "**Verification totals row:**" in report and "**Suite wait row:**" in report
    assert "**Verification panel:**" in report
    assert "Absent under `--since`" in report


def test_the_git_ops_entry_says_one_check_in_n_runs_the_full_tier_again_and_links_the_canary() -> None:
    entry = one_line(section(CLI_REFERENCE, "### `git-ops`"))

    assert (
        "With `canary_every_n_units` set, one check in N runs the full tier again before it decides; "
        "see [The canary](verification.md#the-canary)."
    ) in entry


def test_the_canary_section_names_the_files_the_tags_their_formats_and_the_notes_of_the_constants() -> None:
    canary = one_line(section(PAGE, CANARY_HEADING))
    defect = constants.VERIFICATION_CANARY_DEFECT_LOG_FORMAT.replace("%d", "<n>") % (
        constants.VERIFICATION_CANARY_DEFECT_TAG,
        "<12 hex>",
    )
    note = constants.VERIFICATION_CANARY_NOTE_LOG_FORMAT % (constants.VERIFICATION_CANARY_NOTE_TAG, "<12 hex>", "")

    assert f"`{defect}`" in canary
    assert note.removesuffix("reason=") in canary
    for reason in constants.VERIFICATION_CANARY_NOTE_REASONS:
        assert f"reason={reason}" in canary
    assert f"`{constants.VERIFICATION_CANARY_FILE_NAME}`" in canary
    assert f"`{constants.VERIFICATION_CANARY_LOCK_FILE_NAME}`" in canary
    assert f"`{constants.VERIFICATION_CANARY_FILE_NAME}.tmp`" in canary
    assert (
        f'{{"version": {constants.VERIFICATION_CANARY_STATE_VERSION}, "units_since_canary": <n>, "last_key"' in canary
    )
    assert f"not free within {constants.VERIFICATION_CANARY_LOCK_TIMEOUT_SECONDS} seconds" in canary
    assert [line[:5] for line in section(PAGE, CANARY_HEADING).splitlines() if re.match(r"^\| [a-f] \|", line)] == [
        f"| {case} |" for case in "abcdef"
    ]


def test_the_canary_files_are_the_names_the_code_writes_and_the_state_keys_are_the_ones_the_page_gives() -> None:
    source = inspect.getsource(canary_module)
    canary = one_line(section(PAGE, CANARY_HEADING))

    assert constants.VERIFICATION_CANARY_FILE_NAME == "canary.json"
    assert constants.VERIFICATION_CANARY_LOCK_FILE_NAME == "canary.lock"
    for key in ("version", "units_since_canary", "last_key"):
        assert f'"{key}"' in source
        assert f'"{key}"' in canary


def test_the_read_cap_and_the_provenance_of_the_bulk_readers_are_the_constants_in_the_page() -> None:
    limits = one_line(section(PAGE, "## Limits"))

    assert f"is read up to {constants.VERIFICATION_RECORD_READ_MAX_BYTES} bytes" in limits
    assert "**Reading every record.**" in limits
    assert "**The counter file.**" in limits
    assert "**A forced run inside a commit.**" in limits


def test_the_rate_in_the_totals_is_said_to_round_to_the_nearest_whole_percent_and_a_tie_to_the_even_number() -> None:
    figures = one_line(section(PAGE, FIGURES_HEADING))

    assert (
        "The rate in brackets is the share of the answers that were cache hits, rounded to the nearest whole percent "
        "(a tie goes to the even number: 5 of 8 is 62%), and is left out when nothing was answered."
    ) in figures
    assert stats.hit_percent(5, 8) == 62
    assert stats.hit_percent(3, 8) == 38


def test_the_canary_section_links_what_a_result_means_and_names_the_temporary_file_in_its_table_and_limits() -> None:
    canary = section(PAGE, CANARY_HEADING)
    (case_e,) = [line for line in canary.splitlines() if line.startswith("| e |")]
    temporary = f"`{constants.VERIFICATION_CANARY_FILE_NAME}.tmp`"
    counter = bullet(section(PAGE, "## Limits"), "- **The counter file.**")

    assert "(#what-a-result-means)" in canary
    assert slug("## What a result means") == "what-a-result-means"
    assert temporary in case_e
    assert temporary in counter


def test_the_limits_say_that_the_snapshot_pays_the_read_of_every_record_and_the_listings_read_every_unit() -> None:
    reading = bullet(section(PAGE, "## Limits"), "- **Reading every record.**")

    assert "`write-snapshot` renders the report once per orchestrator iteration and pays it each time" in reading
    assert "also read every unit file they show" in reading
    assert "the warning reads the unit's own file" in reading


def test_the_two_keys_have_the_bounds_the_pages_give_and_the_sample_comment_states_them() -> None:
    share = VERIFICATION_SCHEMA["properties"]["suite_wait_warning_share"]
    canary = VERIFICATION_SCHEMA["properties"]["canary_every_n_units"]
    defaults = VerificationConfig()
    yaml_section = one_line(section(YAML_REFERENCE, YAML_HEADING))
    rows = table_rows(section(YAML_REFERENCE, YAML_HEADING))

    assert (share["exclusiveMinimum"], share["maximum"], canary["minimum"]) == (0, 1, 1)
    assert (defaults.suite_wait_warning_share, defaults.canary_every_n_units) == (None, None)
    assert "a number above 0 and up to 1, project level only" in SAMPLE_CONFIG
    assert "an integer from 1, project level only" in SAMPLE_CONFIG
    for name in ("suite_wait_warning_share", "canary_every_n_units"):
        assert rows[name][3].startswith("Project level only.")
        assert f"{name}:" in yaml_section
        assert f"{name}: " in SAMPLE_CONFIG
    assert "(verification.md#figures-and-the-listing)" in rows["suite_wait_warning_share"][3]
    assert "(verification.md#the-canary)" in rows["canary_every_n_units"][3]
    assert "suite_wait_warning_share" not in rows["repos.<org/repo>"][3]
    assert "canary_every_n_units" not in rows["repos.<org/repo>"][3]


def test_the_two_keys_are_project_level_only_in_the_schema() -> None:
    repos = json.dumps(VERIFICATION_SCHEMA["properties"]["repos"])
    names = ("suite_wait_warning_share", "canary_every_n_units")

    assert set(names) <= set(VERIFICATION_SCHEMA["properties"])
    assert [name for name in names if name in repos] == []
    for definition in VERIFICATION_SCHEMA["definitions"].values():
        assert set(names).isdisjoint(definition.get("properties", {}))


def test_the_six_differences_of_the_opening_hold_the_new_command_and_none_of_the_feature_words() -> None:
    opening = PAGE.split("- [Configuration](#configuration)")[0]

    assert "`run-verification` and `verification-runs` are listed" in opening
    for word in ("commit", "check", "select", "escalate", "guidance", "placeholder", "canary", "report"):
        assert word not in opening


OFF_PHRASE = "no command runs and no file is written"
OFF_DIFFERENCES = "the few differences that remain are listed in docs/verification.md"
OFF_STALE = "nothing changes"
OPENING_END = "- [Configuration](#configuration)"


def sample_config_comment() -> str:
    """The comment lines that end at ``# verification:`` without their ``# `` prefix, as one line."""
    lines = SAMPLE_CONFIG.splitlines()
    end = lines.index("# verification:")
    start = end
    while lines[start - 1].startswith("#"):
        start -= 1
    return one_line(" ".join(line.removeprefix("# ").removeprefix("#") for line in lines[start:end]))


def yaml_reference_enabled_line() -> str:
    lines = section(YAML_REFERENCE, YAML_HEADING).splitlines()
    return next(line for line in lines if line.startswith("  enabled: true"))


OFF_STATEMENTS = [
    pytest.param(
        VERIFICATION_SCHEMA["description"],
        (OFF_PHRASE, OFF_DIFFERENCES, constants.VERIFICATION_AUDIT_CLAUSE),
        True,
        id="schema-description",
    ),
    pytest.param(sample_config_comment(), (OFF_PHRASE, OFF_DIFFERENCES), True, id="sample-config-header"),
    pytest.param(yaml_reference_enabled_line(), (OFF_PHRASE,), True, id="yaml-reference-enabled-line"),
    pytest.param(one_line(PAGE.split(OPENING_END)[0]), (OFF_PHRASE,), False, id="page-opening"),
]


@pytest.mark.parametrize(("text", "required", "forbids_stale"), OFF_STATEMENTS)
def test_the_four_statements_of_the_off_state_say_that_no_command_runs_and_no_file_is_written(
    text: str, required: tuple[str, ...], forbids_stale: bool
) -> None:
    for words in required:
        assert words in text
    if forbids_stale:
        assert OFF_STALE not in text


AUDIT_ITEM = "- [Audit evidence, not tamper-proof](#audit-evidence-not-tamper-proof)"
AUDIT_HEADING = "## Audit evidence, not tamper-proof"
SAFEGUARDS_HEADING = "## Safeguards"
LIMITS_HEADING = "## Limits"
MIGRATION_HEADING = "## Migration"
SAFEGUARDS = [
    "A failure is never a pass",
    "Single flight",
    "A disturbed run is not trusted",
    "The full tier at every commit",
    "No hidden flakiness",
    "Judge independence",
    "Environment variance",
    "The canary",
    "The write guard",
]
MIGRATION_EVENTS = [
    "Turning it on",
    "Units already in flight",
    "A shared checkout",
    "A release that changes the key",
    "A release that changes the record layout",
    "Turning it off again",
    "Turning it on again",
    "A release that does not know the section",
]
SAFEGUARDS_BULLETS = {
    "no-time-based-reuse": (
        "- **No time-based reuse.** A record has no expiry and the key holds no time, so a record is served for as "
        "long as the code state, the commands, the key files and the `exclude` list stay the same, and never because "
        "it is recent. A caller who doubts a record runs the tier again with `--no-cache`."
    ),
    "one-key-per-repository": (
        "- **One key per repository.** The key holds the `org/repo` name and a unit has one target repository, so "
        "every key of a unit carries the same `org/repo`, and units in different repositories never share a record."
    ),
    "one-switch": (
        "- **One switch.** `enabled: false`, or no `verification:` section, turns the whole feature off. No key turns "
        "reuse off alone, and `--no-cache` runs one call again without changing any setting."
    ),
}
CLAUSE_WORDS_MAX = 25
LINK_TARGET = r"\]\(([^)\s]+)\)"


def contents_list() -> list[str]:
    """The contents items of the page: the run of lines that starts at the item for the configuration section."""
    lines = PAGE.splitlines()
    start = lines.index("- [Configuration](#configuration)")
    end = next(index for index in range(start, len(lines)) if not lines[index].startswith("- ["))
    return lines[start:end]


def table_body(table_section: str) -> list[list[str]]:
    """The rows under the header and the rule of the first table of ``table_section``, each as its cells."""
    lines = table_section.splitlines()
    first = next(index for index, line in enumerate(lines) if line.startswith("|"))
    body = []
    for line in lines[first + 2 :]:
        if not line.startswith("|"):
            break
        body.append([cell.strip() for cell in re.split(r"(?<!\\)\|", line)[1:-1]])
    return body


def unresolved_links(text: str) -> list[str]:
    """The targets of the links in ``text`` that name no heading of the page or of the yaml reference and no file."""
    headings = {slug(line) for line in PAGE.splitlines() if line.startswith("#")}
    yaml_headings = {slug(line) for line in YAML_REFERENCE.splitlines() if line.startswith("#")}
    unresolved = []
    for target in re.findall(LINK_TARGET, text):
        path, _, anchor = target.partition("#")
        if not path:
            found = anchor in headings
        elif path == "devbench-yaml-reference.md":
            found = anchor in yaml_headings
        else:
            found = not anchor and (DOCS / path).is_file()
        if not found:
            unresolved.append(target)
    return unresolved


def test_the_safeguards_and_the_migration_sections_are_linked_in_the_order_the_page_gives() -> None:
    contents = contents_list()
    headings = [line for line in PAGE.splitlines() if line.startswith("## ")]
    audit = headings.index(AUDIT_HEADING)

    assert PAGE.splitlines().count(SAFEGUARDS_HEADING) == PAGE.splitlines().count(MIGRATION_HEADING) == 1
    assert (slug(SAFEGUARDS_HEADING), slug(MIGRATION_HEADING)) == ("safeguards", "migration")
    assert headings[audit : audit + 4] == [AUDIT_HEADING, SAFEGUARDS_HEADING, LIMITS_HEADING, MIGRATION_HEADING]
    assert contents.index("- [Safeguards](#safeguards)") == contents.index(AUDIT_ITEM) + 1
    assert contents.index("- [Limits](#limits)") == contents.index("- [Safeguards](#safeguards)") + 1
    assert contents[-2:] == ["- [Limits](#limits)", "- [Migration](#migration)"]


@pytest.mark.parametrize("heading", [SAFEGUARDS_HEADING, MIGRATION_HEADING])
def test_every_link_of_the_safeguards_and_the_migration_sections_resolves(heading: str) -> None:
    text = section(PAGE, heading)

    assert re.findall(LINK_TARGET, text)
    assert unresolved_links(text) == []


def test_the_safeguards_table_has_the_nine_rows_and_the_migration_table_the_eight_events_in_order() -> None:
    safeguards = table_body(section(PAGE, SAFEGUARDS_HEADING))
    migration = table_body(section(PAGE, MIGRATION_HEADING))

    assert [row[0] for row in safeguards] == SAFEGUARDS
    assert [row[0] for row in migration] == MIGRATION_EVENTS


@pytest.mark.parametrize("heading", [SAFEGUARDS_HEADING, MIGRATION_HEADING])
def test_no_row_of_the_two_new_tables_starts_with_a_backtick_because_other_tests_read_those_rows(heading: str) -> None:
    text = section(PAGE, heading)

    assert [line for line in text.splitlines() if line.startswith("| `")] == []
    assert table_rows(text) == {}
    assert first_column(text) == []


@pytest.mark.parametrize("name", SAFEGUARDS)
def test_each_safeguard_row_links_the_section_that_states_it_after_a_short_clause(name: str) -> None:
    (row,) = [row for row in table_body(section(PAGE, SAFEGUARDS_HEADING)) if row[0] == name]
    clause = re.split(r"\[[^\]]*\]\(", row[1], maxsplit=1)[0]

    assert re.search(r"\]\(", row[1])
    assert len(clause.split()) <= CLAUSE_WORDS_MAX


# Row name: the phrase the cell holds, the phrase it must not hold, the heading of a section the row links, and a
# phrase that section holds, so that the clause and its source cannot drift apart.
SAFEGUARD_CLAUSE_FACTS = {
    "A failure is never a pass": (
        "a `fail` is served as evidence and refuses it",
        "is reused",
        "## What a result means",
        "served as evidence without a run",
    ),
    "The full tier at every commit": (
        "Every unit commit and the check at finalize",
        "Every commit and the finalize check",
        "## Before every commit",
        "At `git-ops-finalize` the check also runs",
    ),
    "No hidden flakiness": (
        "not re-run by every caller",
        "retries by itself",
        "## What a result means",
        "a failing state is not re-run by every caller",
    ),
    "Environment variance": (
        "nothing outside the repository is covered",
        "Tool versions",
        "## Limits",
        "does not cover anything outside the repository",
    ),
}


@pytest.mark.parametrize(
    ("name", "held", "not_held", "heading", "basis"),
    [(name, *facts) for name, facts in SAFEGUARD_CLAUSE_FACTS.items()],
    ids=list(SAFEGUARD_CLAUSE_FACTS),
)
def test_the_safeguard_clauses_that_were_wrong_or_unsupported_say_what_the_linked_section_says(
    name: str, held: str, not_held: str, heading: str, basis: str
) -> None:
    (row,) = [row for row in table_body(section(PAGE, SAFEGUARDS_HEADING)) if row[0] == name]

    assert held in row[1]
    assert not_held not in row[1]
    assert f"](#{slug(heading)})" in row[1]
    assert basis in one_line(section(PAGE, heading))


@pytest.mark.parametrize("bullet_text", SAFEGUARDS_BULLETS.values(), ids=list(SAFEGUARDS_BULLETS))
def test_the_three_safeguards_no_section_states_are_in_the_page_once_each(bullet_text: str) -> None:
    assert one_line(PAGE).count(bullet_text) == 1


def test_the_page_names_time_based_reuse_once_and_holds_no_yaml_fence() -> None:
    assert one_line(PAGE).count("time-based reuse") == 1
    assert "```yaml" not in PAGE


def test_the_migration_events_are_followed_by_the_enabling_steps_in_three_numbered_steps() -> None:
    text = section(PAGE, MIGRATION_HEADING)
    lead_in, steps = text.split("**Enabling it.**")
    lines = steps.splitlines()

    assert lead_in.rstrip().splitlines()[-1].startswith("| A release that does not know the section |")
    assert [line[:3] for line in lines if re.match(r"^\d+\. ", line)] == ["1. ", "2. ", "3. "]


def test_the_limits_bullet_on_a_change_that_ends_equal_names_devbench_not_a_phase() -> None:
    limits = section(PAGE, LIMITS_HEADING)

    assert "this phase" not in PAGE
    assert "devbench does not enforce that" in bullet(limits, "- **A change that ends equal.**")


KEY_PHRASES = {
    "key_version": "`key_version`",
    "repo": "`repo`",
    "tier": "`tier`",
    "state_tree": "the worktree tree",
    "commands": "the commands that run",
    "key_files": "`key_files`",
    "exclude": "`exclude`",
    "select": "`select`",
    "selected": "`selected`",
}
TIME_WORDS = ("time", "date", "expir", "ttl", "age", "clock")
REUSE_WORDS = ("cache", "reuse", "ttl")
SELECTION = key_module.Selection(select_sha256="3" * 64, selected_sha256="4" * 64)


def key_document(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    repo: str = CONFIGURED_REPO,
    selection: key_module.Selection | None = None,
) -> dict[str, Any]:
    """The document that ``compute_key`` hashes for a synthetic code state, as the digest function receives it."""
    recorded: list[object] = []
    digest = key_module._sha256_of_json

    def record(value: object) -> str:
        recorded.append(value)
        return digest(value)

    with monkeypatch.context() as patch:
        patch.setattr(key_module, "_sha256_of_json", record)
        key_module.compute_key(
            repo=repo,
            tier=constants.VERIFICATION_TIER_FULL,
            state=state.CodeState(staged_tree="1" * 40, worktree_tree="2" * 40),
            toplevel=tmp_path,
            commands=["true"],
            key_files=[],
            exclude=[],
            selection=selection,
        )
    (document,) = [value for value in recorded if isinstance(value, dict)]
    return document


def test_the_names_of_the_key_document_are_the_names_the_page_table_maps_to_a_phrase(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    full = key_document(monkeypatch, tmp_path)
    selected = key_document(monkeypatch, tmp_path, selection=SELECTION)

    assert set(selected) - set(full) == {"select", "selected"}
    assert set(selected) == set(KEY_PHRASES)


def key_list() -> str:
    """The text of the key section from the sentence that opens the key list up to the line that ends it."""
    text = section(PAGE, "## Code state and key")
    return text[text.index("The key is the SHA-256") : text.index("Not in the key:")]


@pytest.mark.parametrize("name", KEY_PHRASES)
def test_each_name_of_the_key_document_has_its_phrase_in_the_key_section_of_the_page(name: str) -> None:
    assert KEY_PHRASES[name] in key_list()


def test_no_name_of_the_key_document_is_about_time_and_a_pass_record_of_the_year_2001_is_still_decisive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    names = set(key_document(monkeypatch, tmp_path)) | set(key_document(monkeypatch, tmp_path, selection=SELECTION))
    old = store_module.StoredRecord(
        1,
        make_record(key=key_of("1"), started_at="2001-01-01T00:00:00+00:00", ended_at="2001-01-01T00:00:01+00:00"),
    )

    assert [name for name in sorted(names) if any(word in name for word in TIME_WORDS)] == []
    assert old.record.result == constants.VERIFICATION_RESULT_PASS
    assert store_module.decisive_record([old]) is old


def test_a_decisive_fail_is_served_and_an_aborted_record_never_decides() -> None:
    passing = store_module.StoredRecord(1, make_record(key=key_of("1")))
    failing = store_module.StoredRecord(1, make_record(key=key_of("2"), result=constants.VERIFICATION_RESULT_FAIL))
    aborted = store_module.StoredRecord(
        2, make_record(key=key_of("1"), sequence=2, result=constants.VERIFICATION_RESULT_ABORTED)
    )

    assert store_module.decisive_record([failing]) is failing
    assert store_module.decisive_record([passing, aborted]) is passing
    assert store_module.decisive_record([aborted]) is None


def test_one_key_belongs_to_one_repository_because_the_key_holds_the_repo_and_a_unit_has_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    one = key_module.compute_key(
        repo="org/one",
        tier=constants.VERIFICATION_TIER_FULL,
        state=state.CodeState(staged_tree="1" * 40, worktree_tree="2" * 40),
        toplevel=tmp_path,
        commands=["true"],
        key_files=[],
        exclude=[],
    )
    two = key_module.compute_key(
        repo="org/two",
        tier=constants.VERIFICATION_TIER_FULL,
        state=state.CodeState(staged_tree="1" * 40, worktree_tree="2" * 40),
        toplevel=tmp_path,
        commands=["true"],
        key_files=[],
        exclude=[],
    )
    unit_fields = {field.name for field in fields(WorkUnit)}

    assert "repo" in key_document(monkeypatch, tmp_path)
    assert "repo" in unit_fields
    assert "repos" not in unit_fields
    assert one.digest != two.digest


def test_one_switch_turns_the_feature_off_and_no_key_of_the_schema_is_about_reuse() -> None:
    parsed = set(re.findall(r'"(--[a-z-]+)"', inspect.getsource(cli._parse_verification_argv)))
    names = set(schema_names(VERIFICATION_SCHEMA))

    assert [name for name in sorted(names) if any(word in name for word in REUSE_WORDS)] == []
    assert "enabled" in VERIFICATION_SCHEMA["properties"]
    assert "--no-cache" in parsed


LOADER_REFUSALS = {
    "enabled-without-a-full-tier": ("verification:\n  enabled: true\n", "verification.tiers.full"),
    "unknown-top-level-key": ("unknown_section: 1\n", "unknown_section"),
    "unknown-key-of-the-section": ("verification:\n  enabled: false\n  unknown_key: 1\n", "unknown_key"),
}


@pytest.mark.parametrize(("text", "named"), LOADER_REFUSALS.values(), ids=list(LOADER_REFUSALS))
def test_the_loader_refuses_what_the_migration_table_says_it_refuses_and_names_the_key(
    tmp_path: Path, text: str, named: str
) -> None:
    with pytest.raises(ValueError, match=re.escape(named)):
        load(tmp_path, text)


def test_the_schema_rejects_unknown_keys_at_the_top_level_and_in_the_section() -> None:
    assert SCHEMA["additionalProperties"] is False
    assert VERIFICATION_SCHEMA["additionalProperties"] is False


def test_a_record_of_another_layout_version_is_refused_naming_the_file_and_the_field() -> None:
    record = make_record(key=key_of("1"), record_version=constants.VERIFICATION_RECORD_VERSION + 1)

    with pytest.raises(store_module.VerificationStoreError) as refused:
        VerificationRecord.from_document(record.to_document(), source=Path("0001.json"), key=record.key, log=record.log)

    assert "0001.json" in str(refused.value)
    assert "record_version" in str(refused.value)


HOMES = {
    "configuration": "## Configuration",
    "key-composition": "## Code state and key",
    "evidence-format": "## Records",
    "safeguards": "## Safeguards",
    "migration": "## Migration",
}


@pytest.mark.parametrize(("position", "heading"), enumerate(HOMES.values()), ids=list(HOMES))
def test_each_topic_of_the_issue_has_one_heading_a_contents_item_that_resolves_and_its_place_on_the_page(
    position: int, heading: str
) -> None:
    lines = PAGE.splitlines()
    item = f"- [{heading.removeprefix('## ')}](#{slug(heading)})"

    assert lines.count(heading) == 1
    assert item in contents_list()
    assert unresolved_links(item) == []
    assert [line for line in lines if line in HOMES.values()].index(heading) == position


GLOSSARY = (DOCS / "glossary.md").read_text(encoding="utf-8")
GLOSSARY_HEADING = "## Verification terms"
GLOSSARY_TERMS = [
    "verification",
    "code state",
    "key",
    "record",
    "marker",
    "full tier",
    "fast tier",
    "selector",
    "escalation",
    "fallback",
    "suite wait",
    "listing",
    "canary",
    "disagreement",
    "evidence guard",
]


def test_the_glossary_has_a_verification_terms_section_between_the_canonical_table_and_the_usage_notes() -> None:
    lines = GLOSSARY.splitlines()

    assert lines.count(GLOSSARY_HEADING) == 1
    assert lines.index("## Canonical Terms (spec section 1.2)") < lines.index(GLOSSARY_HEADING)
    assert lines.index(GLOSSARY_HEADING) < lines.index("## Usage notes")


def test_the_glossary_table_has_the_fifteen_terms_in_order_each_in_backticks() -> None:
    rows = table_body(section(GLOSSARY, GLOSSARY_HEADING))

    assert [row[0] for row in rows] == [f"`{term}`" for term in GLOSSARY_TERMS]
    assert all(len(row) == 3 for row in rows)


@pytest.mark.parametrize("term", GLOSSARY_TERMS)
def test_each_glossary_term_links_the_page_heading_that_owns_it(term: str) -> None:
    headings = {slug(line) for line in PAGE.splitlines() if line.startswith("#")}
    (row,) = [row for row in table_body(section(GLOSSARY, GLOSSARY_HEADING)) if row[0] == f"`{term}`"]
    (link,) = re.findall(r"\]\(verification\.md(?:#([\w-]+))?\)", row[2])

    assert link in headings | {""}


def test_the_first_glossary_row_says_which_verification_is_meant() -> None:
    (first, *_) = table_body(section(GLOSSARY, GLOSSARY_HEADING))

    assert "<verification-only>" in first[1]


# Term: the phrase its meaning holds, and the phrase it must not hold because the page does not say it.
LOOSE_GLOSSARY_ROWS = {
    "canary": ("looks at every Nth code state", "at every Nth code state that already has"),
    "suite-wait": ("counted per caller", "waiting for the runs of a unit, summed"),
}


@pytest.mark.parametrize(
    ("term", "held", "not_held"),
    [(term.replace("-", " "), *words) for term, words in LOOSE_GLOSSARY_ROWS.items()],
    ids=list(LOOSE_GLOSSARY_ROWS),
)
def test_the_glossary_rows_that_were_loose_say_what_the_page_says(term: str, held: str, not_held: str) -> None:
    (row,) = [row for row in table_body(section(GLOSSARY, GLOSSARY_HEADING)) if row[0] == f"`{term}`"]

    assert held in row[1]
    assert not_held not in row[1]


README = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
README_WORDS = {
    "the-task-runner-line": "By default the `test_review` judge runs the repo's own task runner:",
    "the-command": "`run-tests`",
    "the-switch": "`verification.enabled`",
    "the-link": "[docs/verification.md](docs/verification.md)",
    "the-default-runner": "`make test`",
}
LOOP_LINE = "  |-- Run repo's task runners"
HELPERS_ROW = "| **Orchestrator helpers** |"
TUNING_BULLET = "- **Verification once per code state**"


@pytest.mark.parametrize("words", README_WORDS.values(), ids=list(README_WORDS))
def test_the_readme_test_execution_section_says_what_the_judge_reads_with_verification_on(words: str) -> None:
    assert words in section(README, "### Test execution")


def test_the_readme_loop_diagram_names_the_declared_tiers_and_the_helpers_row_names_the_two_commands() -> None:
    (loop,) = [line for line in README.splitlines() if line.startswith(LOOP_LINE)]
    (helpers,) = [line for line in README.splitlines() if line.startswith(HELPERS_ROW)]

    assert "declared verification tiers" in loop
    assert "`run-tests`, `run-verification`, `verification-runs`, " in helpers
    assert "`merge-batch-pr`, `pr-reply`" in helpers


def test_the_readme_has_a_last_tuning_bullet_for_verification_whose_two_links_resolve() -> None:
    tuning = section(README, "### Common tuning")
    bullets = [line for line in tuning.splitlines() if line.startswith("- ")]
    (bullet_line,) = [line for line in bullets if line.startswith(TUNING_BULLET)]
    links = re.findall(r"\]\(docs/([^)#\s]+)#([^)\s]+)\)", bullet_line)
    headings = {
        "verification.md": {slug(line) for line in PAGE.splitlines() if line.startswith("#")},
        "devbench-yaml-reference.md": {slug(line) for line in YAML_REFERENCE.splitlines() if line.startswith("#")},
    }

    assert bullets[-1] == bullet_line
    assert [name for name, _ in links] == ["verification.md", "devbench-yaml-reference.md"]
    assert links[0][1] == slug(MIGRATION_HEADING)
    assert all(anchor in headings[name] for name, anchor in links)


def test_the_tool_table_of_the_plugin_architecture_page_has_one_run_verification_row_after_run_tests() -> None:
    lines = PLUGIN_ARCHITECTURE.splitlines()
    tiers = "\\|".join(constants.VERIFICATION_TIERS)
    row = f"| `devbench run-verification <id> --tier {tiers} [--no-cache]` |"
    run_tests = f"| `devbench run-tests <id> [--tier {tiers}] [--no-cache]` |"

    (index,) = [index for index, line in enumerate(lines) if line.startswith(row)]
    assert lines[index - 1].startswith(run_tests)


def test_the_module_map_of_the_architecture_page_has_one_verification_row_after_reporting() -> None:
    lines = ARCHITECTURE.splitlines()
    (index,) = [index for index, line in enumerate(lines) if line.startswith("| Verification | ")]

    assert lines[index - 1].startswith("| Reporting | ")
    assert "`src/devbench/verification/`" in lines[index]
    assert (REPO_ROOT / "src" / "devbench" / "verification").is_dir()
    assert "[verification.md](verification.md)" in lines[index]
    assert unresolved_links(lines[index]) == []


def test_the_architecture_page_points_from_the_annotated_yaml_to_the_reference_and_from_its_glossary() -> None:
    lines = ARCHITECTURE.splitlines()
    (paragraph,) = [line for line in lines if line.startswith("The `verification:` section is not in this example")]
    (bullet_line,) = [line for line in lines if line.startswith("- **Verification terms** -- ")]
    glossary = section(ARCHITECTURE, "## 12. Glossary").splitlines()
    glossary_headings = {slug(line) for line in GLOSSARY.splitlines() if line.startswith("#")}
    (anchor,) = re.findall(r"\]\(glossary\.md#([^)\s]+)\)", bullet_line)

    assert (
        "[the yaml reference](devbench-yaml-reference.md#verification----run-each-gate-once-per-code-state)"
        in paragraph
    )
    assert unresolved_links(paragraph) == []
    assert [line for line in glossary if line.startswith("- **")][-1] == bullet_line
    assert anchor in glossary_headings


QUICKSTART = (DOCS / "skills" / "configure-devbench.md").read_text(encoding="utf-8")
ONBOARDING = (DOCS / "onboarding.md").read_text(encoding="utf-8")


def configure_step() -> str:
    """The text of the optional verification step of the configure skill, up to the next step."""
    match = re.search(
        r"^## Step \d+ -- verification section \(optional\)\n(.*?)(?=^## )",
        CONFIGURE_SKILL.read_text(encoding="utf-8"),
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None
    return match[1]


@pytest.mark.parametrize("name", sorted(set(schema_names(VERIFICATION_SCHEMA))))
def test_the_configure_step_names_every_key_of_the_schema(name: str) -> None:
    assert re.search(rf"\b{name}\b", configure_step())


def test_the_configure_quickstart_lists_the_verification_section_before_the_final_write_and_counts_nothing() -> None:
    assert QUICKSTART.index("**verification section**") < QUICKSTART.index("**Final validation and write**")
    assert "17 sections" not in QUICKSTART
    assert "all 17" not in QUICKSTART


def test_the_onboarding_page_lists_the_verification_section_and_counts_no_sections() -> None:
    (sentence,) = re.findall(r"^2\. The skill walks through .*?(?=^3\. )", ONBOARDING, re.MULTILINE | re.DOTALL)

    assert "`verification`" in one_line(sentence)
    assert "walks through 16" not in ONBOARDING
