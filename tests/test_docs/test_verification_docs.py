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
from devbench.verification import lookup, state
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
SCHEMA = json.loads((REPO_ROOT / "src" / "devbench" / "config-schema.json").read_text(encoding="utf-8"))
VERIFICATION_SCHEMA = SCHEMA["properties"]["verification"]
YAML_HEADING = "## `verification:` -- run each gate once per code state"
CLI_HEADING = "### `run-verification`"
RUN_TESTS_HEADING = "### `run-tests`"
READ_UNIT_HEADING = "### `read-unit`"
READER_HEADING = "## How judges read a record"
PLUGIN_ROOT = REPO_ROOT / "plugin" / "devbench-orchestrate"
GUARD_SCRIPT = PLUGIN_ROOT / "scripts" / "guard-verification-evidence.sh"
HOOKS_JSON = PLUGIN_ROOT / "hooks" / "hooks.json"
FLAG = r"(?<![\w#-])--[a-z]+(?:-[a-z]+)*"
CANONICAL_START = "<!-- canonical-sentences:start -->"
CANONICAL_END = "<!-- canonical-sentences:end -->"
CONFIGURED_REPO = "org/repo"
REPO_BLOCK = f"repos:\n  {CONFIGURED_REPO}:\n    checkout_directory: repo\n    default_branch: main\n"
FORBIDDEN_WORDS = ("tamper-resistant", "immutable")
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
    texts += [section(CLI_REFERENCE, RUN_TESTS_HEADING), cli._COMMANDS["run-tests"][2]]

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
        "With the feature off, six things differ: `run-verification` is listed; `log-tdd`, `log-comment` and "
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


def test_the_page_says_that_the_object_reaches_every_caller_of_the_flag_and_only_reads() -> None:
    page = one_line(reader_section())

    assert "advisory text for every caller of the flag" in page
    assert "The plain `read-unit <id>` has no such key." in page
    assert (
        "starts no verification command, writes no record, lock, marker or log, and writes nothing to standard error"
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

    assert '      "content": "<full work unit markdown>",\n      "verification": {...}\n    }' in docstring
    assert 'the optional last key ``"verification": {...}`` reports the record' in one_line(docstring)


def test_the_limits_name_read_unit_among_the_calls_that_can_wait_for_a_file() -> None:
    limits = one_line(section(PAGE, "## Limits"))

    assert "`read-unit --strip-comments`" in limits.split("**Files in a records directory.**")[1].split("- **")[0]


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


def test_the_read_unit_entry_says_which_flag_adds_the_object_and_where_its_keys_are() -> None:
    entry = one_line(section(CLI_REFERENCE, READ_UNIT_HEADING))

    assert "a last key, `verification`," in entry
    assert "read-only report" in entry
    assert "every caller of the flag" in entry
    assert "(verification.md#how-judges-read-a-record)" in entry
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
