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
from pathlib import Path
from typing import Any

import pytest
import yaml

from devbench import cli, constants
from devbench.config_loader import VerificationConfig, load_runtime_config
from devbench.verification import state
from devbench.verification.key import KeyComponents
from devbench.verification.store import VerificationRecord

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCS = REPO_ROOT / "docs"
PAGE = (DOCS / "verification.md").read_text(encoding="utf-8")
YAML_REFERENCE = (DOCS / "devbench-yaml-reference.md").read_text(encoding="utf-8")
CLI_REFERENCE = (DOCS / "cli-reference.md").read_text(encoding="utf-8")
SAMPLE_CONFIG = (REPO_ROOT / "sample-config.yaml").read_text(encoding="utf-8")
SCHEMA = json.loads((REPO_ROOT / "src" / "devbench" / "config-schema.json").read_text(encoding="utf-8"))
VERIFICATION_SCHEMA = SCHEMA["properties"]["verification"]
YAML_HEADING = "## `verification:` -- run each gate once per code state"
CLI_HEADING = "### `run-verification`"
CANONICAL_START = "<!-- canonical-sentences:start -->"
CANONICAL_END = "<!-- canonical-sentences:end -->"
CONFIGURED_REPO = "org/repo"
REPO_BLOCK = f"repos:\n  {CONFIGURED_REPO}:\n    checkout_directory: repo\n    default_branch: main\n"
FORBIDDEN_WORDS = ("tamper-resistant", "immutable")
SOURCE_ROOTS = (
    REPO_ROOT / "src" / "devbench" / "verification",
    REPO_ROOT / "src" / "devbench" / "utils" / "locking.py",
    REPO_ROOT / "tests" / "test_verification",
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
        "key_files",
        "exclude",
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


def test_the_commented_block_of_the_sample_config_loads(tmp_path: Path) -> None:
    lines = SAMPLE_CONFIG.splitlines()
    start = lines.index("# verification:")
    block = [line.removeprefix("# ").removeprefix("#") for line in lines[start:]]
    text = "\n".join(block).replace("matthew-dresden/devbench:", f"{CONFIGURED_REPO}:") + "\n"

    verification = load(tmp_path, text)

    assert verification.enabled is True
    assert verification.key_files == ("uv.lock",)


def test_the_fields_of_a_record_are_the_fields_the_page_lists() -> None:
    listed = first_column(section(PAGE, "## Records").split("`record_version` is 1.")[1])

    assert listed == [field.name for field in fields(VerificationRecord)]


def test_the_key_components_are_those_a_record_keeps() -> None:
    row = next(line for line in PAGE.splitlines() if line.startswith("| `key_components` |"))
    kept = KeyComponents("", "", "", (), "").to_document()

    assert set(re.findall(r"`([a-z_0-9]+)`", row)) - {"key_components"} == set(kept)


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
    parsed = set(re.findall(r'"(--[a-z-]+)"', inspect.getsource(cli._parse_run_verification_argv)))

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
        "guards fail open and have operator overrides",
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
    stating = [page.name for page in sorted(DOCS.glob("*.md")) if "fresh pass record" in page.read_text("utf-8")]

    assert stating == ["verification.md"]
    assert constants.VERIFICATION_AUDIT_CLAUSE in VERIFICATION_SCHEMA["description"]
    assert constants.VERIFICATION_AUDIT_CLAUSE in cli._COMMANDS["run-verification"][2]
    assert constants.VERIFICATION_AUDIT_CLAUSE in SAMPLE_CONFIG
    assert constants.VERIFICATION_AUDIT_CLAUSE.endswith("see docs/verification.md.")
    assert prefix in PAGE


@pytest.mark.parametrize("word", FORBIDDEN_WORDS)
def test_the_issue_words_for_the_guarantee_are_not_repository_text(word: str) -> None:
    texts = [PAGE, section(YAML_REFERENCE, YAML_HEADING), section(CLI_REFERENCE, CLI_HEADING), SAMPLE_CONFIG]
    texts += [json.dumps(VERIFICATION_SCHEMA), cli._COMMANDS["run-verification"][2]]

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


def test_the_page_says_what_an_agent_can_and_cannot_do_with_the_marker_tag() -> None:
    page = one_line(PAGE)

    assert (
        "The three commands an agent uses to add a comment (`log-tdd`, `log-comment` and `log-verdict`) reject text "
        "that contains the tag. Other commands that take free text do not check for it yet. The marker is a "
        "convenience for a reader of the unit file; the record is the evidence."
    ) in page
    assert "cannot write the tag" not in page


def test_the_page_says_with_the_feature_off_three_things_differ() -> None:
    assert (
        "With the feature off, three things differ: `run-verification` is listed; `log-tdd`, `log-comment` and "
        f"`log-verdict` refuse text that contains `[{constants.VERIFICATION_MARKER_TAG}]`; and `config-resolve` "
        "accepts `verification` and lists it among the valid fields. Everything else is unchanged."
    ) in one_line(PAGE)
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
    tier_keys = VERIFICATION_SCHEMA["definitions"]["tier"]["properties"]
    top_level = set(VERIFICATION_SCHEMA["properties"]) - {"tiers", "repos"}

    assert set(rows) == top_level | {f"tiers.<{tiers}>.{name}" for name in tier_keys} | {"repos.<org/repo>"}


def test_the_defaults_and_the_minimum_in_the_pages_are_those_of_the_code_and_the_schema() -> None:
    defaults = VerificationConfig()
    rows = table_rows(section(YAML_REFERENCE, YAML_HEADING))
    tiers = "|".join(constants.VERIFICATION_TIERS)
    minimum = VERIFICATION_SCHEMA["definitions"]["tier"]["properties"]["timeout_seconds"]["minimum"]
    enabled = str(defaults.enabled).lower()

    assert rows["enabled"][2] == f"`{enabled}`"
    assert rows["key_files"][2] == f"`{list(defaults.key_files)}`".replace("'", "")
    assert rows["exclude"][2] == f"`{list(defaults.exclude)}`".replace("'", "")
    assert rows[f"tiers.<{tiers}>.timeout_seconds"][1] == f"integer >= {minimum}"
    assert f"enabled: true                    # default {enabled};" in section(YAML_REFERENCE, YAML_HEADING)
    assert f"enabled: turn verification on (default {enabled})." in SAMPLE_CONFIG


def test_every_link_to_the_verification_page_and_to_the_new_entries_resolves() -> None:
    headings = {slug(line) for line in PAGE.splitlines() if line.startswith("#")}
    yaml_headings = {slug(line) for line in YAML_REFERENCE.splitlines() if line.startswith("#")}
    cli_headings = {slug(line) for line in CLI_REFERENCE.splitlines() if line.startswith("#")}
    linked = re.findall(r"verification\.md#([\w-]+)", YAML_REFERENCE + CLI_REFERENCE)

    assert linked
    assert set(linked) <= headings
    assert set(re.findall(r"devbench-yaml-reference\.md#([\w-]+)", PAGE + CLI_REFERENCE)) <= yaml_headings
    assert set(re.findall(r"cli-reference\.md#([\w-]+)", PAGE + YAML_REFERENCE)) <= cli_headings
    assert set(re.findall(r"\]\(#([\w-]+)\)", PAGE)) <= headings
