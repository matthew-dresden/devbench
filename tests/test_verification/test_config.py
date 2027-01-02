"""The ``verification`` config section: schema, load-time checks, per-repo overrides and the off default."""

from __future__ import annotations

import copy
import dataclasses
import json
import textwrap
from pathlib import Path
from typing import Any

import pytest

from devbench import config_loader, constants
from devbench.config_loader import RuntimeConfig, load_runtime_config

REPOS = "repos:\n  org/repo-a: {}\n  org/repo-b: {}\n"
DOCUMENTED_SECTION = """\
verification:
  enabled: true
  tiers:
    fast:
      commands:
        - make lint
      timeout_seconds: 120
    full:
      commands:
        - make lint
        - sh -c 'make test | tail -n 5'
      timeout_seconds: 1800
  key_files:
    - uv.lock
  exclude:
    - "generated/**"
  repos:
    org/repo-b:
      enabled: true
      tiers:
        full:
          commands:
            - make check
      key_files: []
      exclude:
        - "dist/**"
"""
PROJECT_SECTION = """\
verification:
  enabled: true
  tiers:
    fast:
      commands: [make lint, make types]
      timeout_seconds: 60
    full:
      commands: [make test]
      timeout_seconds: 900
  key_files: [uv.lock, Dockerfile]
  exclude: ["generated/**"]
  repos:
    org/repo-b:
"""


def load(tmp_path: Path, verification: str, repos: str = REPOS) -> RuntimeConfig:
    config_file = tmp_path / "devbench.yaml"
    config_file.write_text(repos + textwrap.dedent(verification), encoding="utf-8")
    return load_runtime_config(config_file, {})


def tier(
    commands: tuple[str, ...],
    timeout_seconds: int | None = None,
    **selection: Any,
) -> config_loader.VerificationTierConfig:
    """A tier config; ``selection`` holds ``select`` and ``select_timeout_seconds`` when the test sets them."""
    return config_loader.VerificationTierConfig(commands=commands, timeout_seconds=timeout_seconds, **selection)


def test_schema_accepts_the_documented_section(tmp_path: Path) -> None:
    verification = load(tmp_path, DOCUMENTED_SECTION).verification

    assert verification.enabled is True
    assert verification.tiers == {
        "fast": tier(("make lint",), 120),
        "full": tier(("make lint", "sh -c 'make test | tail -n 5'"), 1800),
    }
    assert verification.key_files == ("uv.lock",)
    assert verification.exclude == ("generated/**",)
    repo_b = verification.repos["org/repo-b"]
    assert repo_b.enabled is True
    assert repo_b.tiers == {"full": tier(("make check",))}
    assert repo_b.key_files == ()
    assert repo_b.exclude == ("dist/**",)


@pytest.mark.parametrize(
    "section",
    [
        "verification:\n  bogus: 1\n",
        "verification:\n  select: make selected\n",
        "verification:\n  tiers:\n    bogus:\n      commands: [make test]\n",
        "verification:\n  tiers:\n    full:\n      commands: [make test]\n      bogus: 1\n",
        "verification:\n  tiers:\n    fast:\n      commands: [make lint]\n      select_timeout: 5\n",
        "verification:\n  tiers:\n    fast:\n      commands: [make lint]\n      escalate_paths: ['src/**']\n",
        "verification:\n  repos:\n    org/repo-a:\n      select: make selected\n",
        "verification:\n  repos:\n    org/repo-a:\n      bogus: 1\n",
        "verification:\n  repos:\n    no-slash:\n      enabled: true\n",
        "verification:\n  repos:\n    org/repo-a:\n      tiers:\n        bogus:\n          commands: [make test]\n",
        "verification:\n  repos:\n    org/repo-a:\n      tiers:\n        full:\n          commands: [make test]\n"
        "          bogus: 1\n",
        "verification:\n  repos:\n    org/repo-a:\n      repos: {}\n",
    ],
    ids=[
        "section",
        "select-outside-a-tier",
        "tier-name",
        "tier-key",
        "fast-tier-misspelt-timeout",
        "escalate-paths-inside-a-tier",
        "select-in-a-repo-entry",
        "repo-key",
        "repo-name",
        "repo-tier-name",
        "repo-tier-key",
        "repo-nested-repos",
    ],
)
def test_schema_rejects_unknown_keys_at_every_level(tmp_path: Path, section: str) -> None:
    with pytest.raises(ValueError, match="failed schema validation"):
        load(tmp_path, section)


@pytest.mark.parametrize(
    "section",
    [
        "verification:\n  tiers:\n    full:\n      commands: [make test]\n      timeout_seconds: 0\n",
        "verification:\n  tiers:\n    full:\n      commands: [make test]\n      timeout_seconds: '5'\n",
        "verification:\n  enabled: 'yes'\n",
        "verification:\n  tiers:\n    full:\n      timeout_seconds: 60\n",
        "verification:\n  key_files: ['']\n",
        "verification:\n  exclude: ['']\n",
    ],
    ids=["timeout-zero", "timeout-text", "enabled-text", "tier-without-commands", "empty-key-file", "empty-exclude"],
)
def test_schema_rejects_invalid_values(tmp_path: Path, section: str) -> None:
    with pytest.raises(ValueError, match="failed schema validation"):
        load(tmp_path, section)


def test_enabled_defaults_to_false(tmp_path: Path) -> None:
    assert load(tmp_path, "").verification.enabled is False
    declared = load(tmp_path, "verification:\n  tiers:\n    full:\n      commands: [make test]\n")
    assert declared.verification.enabled is False
    assert config_loader.get_effective_verification("org/repo-a", declared).enabled is False


def test_full_tier_required_when_enabled(tmp_path: Path) -> None:
    section = "verification:\n  enabled: true\n  tiers:\n    fast:\n      commands: [make lint]\n"
    with pytest.raises(ValueError, match=r"verification\.tiers\.full"):
        load(tmp_path, section)


def test_full_tier_required_per_repo_when_effective_enabled(tmp_path: Path) -> None:
    section = "verification:\n  repos:\n    org/repo-b:\n      enabled: true\n"
    with pytest.raises(ValueError, match=r"verification.*org/repo-b"):
        load(tmp_path, section)


def test_a_repo_that_overrides_only_the_fast_tier_still_has_the_inherited_full_tier(tmp_path: Path) -> None:
    section = (
        "verification:\n  enabled: true\n  tiers:\n    full:\n      commands: [make test]\n"
        "  repos:\n    org/repo-b:\n      tiers:\n        fast:\n          commands: [make lint]\n"
    )
    config = load(tmp_path, section)

    assert "full" in config_loader.get_effective_verification("org/repo-b", config).tiers


@pytest.mark.parametrize(
    ("commands", "message"),
    [
        ("[]", "failed schema validation"),
        ('[""]', "failed schema validation"),
        ('["   "]', r"verification\.tiers\.full\.commands\[0\]"),
    ],
    ids=["no-commands", "empty-command", "blank-command"],
)
def test_empty_commands_are_rejected(tmp_path: Path, commands: str, message: str) -> None:
    section = f"verification:\n  enabled: true\n  tiers:\n    full:\n      commands: {commands}\n"
    with pytest.raises(ValueError, match=message):
        load(tmp_path, section)


@pytest.mark.parametrize(
    ("section", "named"),
    [
        (
            "verification:\n  enabled: true\n  tiers:\n    full:\n      commands:\n        - make test\n"
            '        - "echo \'unterminated"\n',
            r"verification\.tiers\.full\.commands\[1\]",
        ),
        (
            "verification:\n  repos:\n    org/repo-a:\n      tiers:\n        fast:\n          commands:\n"
            '            - "echo \'unterminated"\n',
            r"verification\.repos\.org/repo-a\.tiers\.fast\.commands\[0\]",
        ),
    ],
    ids=["project", "repo"],
)
def test_unparseable_command_is_rejected(tmp_path: Path, section: str, named: str) -> None:
    with pytest.raises(ValueError, match=named):
        load(tmp_path, section)


@pytest.mark.parametrize("level", ["project", "repo"])
@pytest.mark.parametrize(
    "entry", ["/etc/passwd", "../outside", "a/../b", "src/*.py", "file?.txt", "dir/[ab]"], ids=lambda entry: entry
)
def test_key_files_reject_absolute_parent_and_glob_entries(tmp_path: Path, level: str, entry: str) -> None:
    if level == "project":
        section = f"verification:\n  key_files:\n    - '{entry}'\n"
        named = r"verification\.key_files"
    else:
        section = f"verification:\n  repos:\n    org/repo-a:\n      key_files:\n        - '{entry}'\n"
        named = r"verification\.repos\.org/repo-a\.key_files"
    with pytest.raises(ValueError, match=named):
        load(tmp_path, section)


@pytest.mark.parametrize(
    ("override", "key_files", "exclude", "fast", "full"),
    [
        ("      key_files: [other.lock]\n", ("other.lock",), None, None, None),
        ("      key_files: []\n", (), None, None, None),
        ("      exclude: ['dist/**']\n", None, ("dist/**",), None, None),
        ("      exclude: []\n", None, (), None, None),
        ("      tiers:\n        fast:\n          commands: [make quick]\n", None, None, (("make quick",), None), None),
        (
            "      tiers:\n        full:\n          commands: [make all]\n          timeout_seconds: 30\n",
            None,
            None,
            None,
            (("make all",), 30),
        ),
        ("      enabled: true\n", None, None, None, None),
    ],
    ids=[
        "key-files-replace",
        "key-files-replace-with-none",
        "exclude-replace",
        "exclude-replace-with-none",
        "a-tier-replaces-the-whole-tier-timeout-included",
        "the-other-tier-is-inherited",
        "nothing-else-is-touched",
    ],
)
def test_repo_override_replaces_lists_and_whole_tiers(
    tmp_path: Path,
    override: str,
    key_files: tuple[str, ...] | None,
    exclude: tuple[str, ...] | None,
    fast: tuple[tuple[str, ...], int | None] | None,
    full: tuple[tuple[str, ...], int | None] | None,
) -> None:
    config = load(tmp_path, PROJECT_SECTION + override)

    inherited = config_loader.get_effective_verification("org/repo-a", config)
    effective = config_loader.get_effective_verification("org/repo-b", config)

    assert inherited == config_loader.EffectiveVerification(
        enabled=True,
        tiers={"fast": tier(("make lint", "make types"), 60), "full": tier(("make test",), 900)},
        key_files=("uv.lock", "Dockerfile"),
        exclude=("generated/**",),
    )
    assert effective.key_files == (inherited.key_files if key_files is None else key_files)
    assert effective.exclude == (inherited.exclude if exclude is None else exclude)
    assert effective.tiers["fast"] == (inherited.tiers["fast"] if fast is None else tier(*fast))
    assert effective.tiers["full"] == (inherited.tiers["full"] if full is None else tier(*full))


@pytest.mark.parametrize(
    ("project", "repo", "effective"),
    [
        ("true", None, True),
        ("true", "false", False),
        ("false", "true", True),
        ("false", None, False),
    ],
    ids=["inherited-on", "repo-off-wins", "repo-on-wins", "inherited-off"],
)
def test_repo_override_enabled_wins_over_project(
    tmp_path: Path, project: str, repo: str | None, effective: bool
) -> None:
    section = f"verification:\n  enabled: {project}\n  tiers:\n    full:\n      commands: [make test]\n"
    if repo is not None:
        section += f"  repos:\n    org/repo-b:\n      enabled: {repo}\n"
    config = load(tmp_path, section)

    assert config_loader.get_effective_verification("org/repo-b", config).enabled is effective


def test_get_effective_verification_has_no_side_effects(tmp_path: Path) -> None:
    config = load(tmp_path, DOCUMENTED_SECTION)
    before = copy.deepcopy(config)

    for repo in ("org/repo-a", "org/repo-b", "org/not-configured"):
        result = config_loader.get_effective_verification(repo, config)
        result.tiers["extra"] = tier(("make extra",))
        result.tiers.pop("full")

    assert config == before


def test_default_runtime_config_is_disabled() -> None:
    config = RuntimeConfig()

    assert config.verification == config_loader.VerificationConfig()
    assert config.verification.enabled is False
    assert config_loader.get_effective_verification("org/repo-a", config).enabled is False


FAST_TIER_SECTION = """\
verification:
  enabled: true
  escalate_paths: ["pyproject.toml", "src/**"]
  tiers:
    fast:
      commands: ["check-tool {selected}", "check-other"]
      select: list-affected --changed
      select_timeout_seconds: 7
    full:
      commands: [make test]
  repos:
    org/repo-b:
      escalate_paths: ["only/**"]
      tiers:
        fast:
          commands: ["other-tool -- {selected}"]
          select: other-selector
          select_timeout_seconds: 3
"""


def fast_section(
    *, project_fast: str = "      commands: [make lint]\n", full: str = "      commands: [make test]\n", repo: str = ""
) -> str:
    """A section whose project ``fast`` tier is ``project_fast`` (the lines under ``fast:``) and whose ``full`` tier is
    ``full``; ``repo`` is appended as the entry of ``org/repo-b``."""
    return f"verification:\n  enabled: true\n  tiers:\n    fast:\n{project_fast}    full:\n{full}" + (
        f"  repos:\n    org/repo-b:\n{repo}" if repo else ""
    )


def test_the_fast_tier_accepts_select_select_timeout_and_escalate_paths_at_both_levels(tmp_path: Path) -> None:
    verification = load(tmp_path, FAST_TIER_SECTION).verification

    assert verification.tiers["fast"] == tier(
        ("check-tool {selected}", "check-other"), None, select="list-affected --changed", select_timeout_seconds=7
    )
    assert verification.escalate_paths == ("pyproject.toml", "src/**")
    repo_b = verification.repos["org/repo-b"]
    assert repo_b.tiers["fast"] == tier(
        ("other-tool -- {selected}",), None, select="other-selector", select_timeout_seconds=3
    )
    assert repo_b.escalate_paths == ("only/**",)
    assert verification.repos == {"org/repo-b": repo_b}
    longest = FAST_TIER_SECTION.replace("select_timeout_seconds: 7", "select_timeout_seconds: 3600")
    assert load(tmp_path, longest).verification.tiers["fast"].select_timeout_seconds == 3600


def test_a_fast_tier_without_a_selector_has_no_select_and_the_default_timeout(tmp_path: Path) -> None:
    section = fast_section(project_fast="      commands: [make lint]\n")

    declared = load(tmp_path, section).verification.tiers["fast"]

    assert declared.select is None
    assert declared.select_timeout_seconds == constants.VERIFICATION_SELECT_TIMEOUT_DEFAULT_SECONDS
    assert declared == config_loader.VerificationTierConfig(commands=("make lint",))
    assert constants.VERIFICATION_SELECT_TIMEOUT_DEFAULT_SECONDS == 60


def test_a_section_without_escalate_paths_has_none(tmp_path: Path) -> None:
    config = load(tmp_path, fast_section(project_fast="      commands: [make lint]\n"))

    assert config.verification.escalate_paths == ()
    assert config_loader.VerificationConfig().escalate_paths == ()
    assert config_loader.VerificationRepoConfig().escalate_paths is None
    assert config_loader.get_effective_verification("org/repo-a", config).escalate_paths == ()


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ("", ("pyproject.toml", "src/**")),
        ("      escalate_paths: ['only/**']\n", ("only/**",)),
        ("      escalate_paths: []\n", ()),
    ],
    ids=["inherited", "replaced", "replaced-with-none"],
)
def test_a_repo_list_of_escalate_paths_replaces_the_project_list(
    tmp_path: Path, override: str, expected: object
) -> None:
    project = FAST_TIER_SECTION.partition("  repos:")[0]
    section = project + "  repos:\n    org/repo-b:\n" + (override or "      enabled: true\n")

    config = load(tmp_path, section)

    assert config_loader.get_effective_verification("org/repo-a", config).escalate_paths == ("pyproject.toml", "src/**")
    assert config_loader.get_effective_verification("org/repo-b", config).escalate_paths == expected


def test_a_repo_that_declares_a_fast_tier_replaces_the_whole_tier_and_inherits_no_select(tmp_path: Path) -> None:
    section = fast_section(
        project_fast=(
            "      commands: ['check-tool {selected}']\n      select: list-affected\n      select_timeout_seconds: 9\n"
        ),
        repo="      tiers:\n        fast:\n          commands: ['plain-check']\n",
    )

    config = load(tmp_path, section)

    inherited = config_loader.get_effective_verification("org/repo-a", config).tiers["fast"]
    replaced = config_loader.get_effective_verification("org/repo-b", config).tiers["fast"]
    assert inherited == tier(("check-tool {selected}",), None, select="list-affected", select_timeout_seconds=9)
    assert replaced == tier(("plain-check",))
    assert replaced.select is None


@pytest.mark.parametrize("enabled", ["true", "false"])
def test_enabled_does_not_change_what_the_fast_keys_load_as(tmp_path: Path, enabled: str) -> None:
    section = FAST_TIER_SECTION.replace("enabled: true", f"enabled: {enabled}", 1)

    verification = load(tmp_path, section).verification

    assert verification.enabled is (enabled == "true")
    assert verification.tiers["fast"].select == "list-affected --changed"
    assert verification.escalate_paths == ("pyproject.toml", "src/**")


@pytest.mark.parametrize(
    "section",
    [
        "verification:\n  tiers:\n    full:\n      commands: [make test]\n      select: list-affected\n",
        "verification:\n  tiers:\n    full:\n      commands: [make test]\n      select_timeout_seconds: 5\n",
        "verification:\n  repos:\n    org/repo-a:\n      tiers:\n        full:\n          commands: [make test]\n"
        "          select: list-affected\n",
        "verification:\n  repos:\n    org/repo-a:\n      tiers:\n        full:\n          commands: [make test]\n"
        "          select_timeout_seconds: 5\n",
    ],
    ids=["project-select", "project-select-timeout", "repo-select", "repo-select-timeout"],
)
def test_the_full_tier_has_no_select_at_either_level(tmp_path: Path, section: str) -> None:
    with pytest.raises(ValueError, match="failed schema validation"):
        load(tmp_path, section)


@pytest.mark.parametrize(
    "tier_lines",
    [
        "      commands: [make lint]\n      select: ''\n",
        "      commands: [make lint]\n      select: 7\n",
        "      commands: [make lint]\n      select: x\n      select_timeout_seconds: 0\n",
        "      commands: [make lint]\n      select: x\n      select_timeout_seconds: '5'\n",
        "      commands: [make lint]\n      select: x\n      select_timeout_seconds: 1.5\n",
        "      commands: [make lint]\n      select: x\n      select_timeout_seconds: 3601\n",
        "      commands: [make lint]\n      select: x\n      select_timeout_seconds: 999999999\n",
    ],
    ids=[
        "empty-select",
        "numeric-select",
        "timeout-zero",
        "timeout-text",
        "timeout-fraction",
        "timeout-over-the-maximum",
        "timeout-no-limit-idiom",
    ],
)
def test_the_schema_rejects_an_invalid_select_or_select_timeout(tmp_path: Path, tier_lines: str) -> None:
    with pytest.raises(ValueError, match="failed schema validation"):
        load(tmp_path, f"verification:\n  tiers:\n    fast:\n{tier_lines}")


@pytest.mark.parametrize(
    "line",
    ["  escalate_paths: ['']\n", "  escalate_paths: [1]\n", "  escalate_paths: src/**\n"],
    ids=["empty-entry", "number-entry", "not-a-list"],
)
def test_the_schema_rejects_an_invalid_escalate_paths_at_both_levels(tmp_path: Path, line: str) -> None:
    repo_line = "  repos:\n    org/repo-a:\n" + line.replace("  escalate", "      escalate", 1)

    for section in (f"verification:\n{line}", f"verification:\n{repo_line}"):
        with pytest.raises(ValueError, match="failed schema validation"):
            load(tmp_path, section)


PLACEHOLDER_ERRORS = [
    pytest.param(
        "project",
        "check-tool --only={selected}",
        r"verification\.tiers\.fast\.commands\[0\].*\{selected\}.*inside a longer argument",
        id="project-in-a-longer-argument",
    ),
    pytest.param(
        "project",
        "check-tool {selected} {selected}",
        r"verification\.tiers\.fast\.commands\[0\].*more than once",
        id="project-twice",
    ),
    pytest.param(
        "repo",
        "check-tool x{selected}",
        r"verification\.repos\.org/repo-b\.tiers\.fast\.commands\[0\].*inside a longer argument",
        id="repo-in-a-longer-argument",
    ),
    pytest.param(
        "repo",
        "check-tool {selected} -- {selected}",
        r"verification\.repos\.org/repo-b\.tiers\.fast\.commands\[0\].*more than once",
        id="repo-twice",
    ),
]


@pytest.mark.parametrize(("level", "command", "named"), PLACEHOLDER_ERRORS)
def test_a_placeholder_that_is_not_one_whole_argument_once_is_a_load_error(
    tmp_path: Path, level: str, command: str, named: str
) -> None:
    if level == "project":
        section = fast_section(project_fast=f"      commands: ['{command}']\n      select: list-affected\n")
    else:
        section = fast_section(
            project_fast="      commands: [make lint]\n",
            repo=f"      tiers:\n        fast:\n          commands: ['{command}']\n          select: list-affected\n",
        )

    with pytest.raises(ValueError, match=named):
        load(tmp_path, section)


@pytest.mark.parametrize("level", ["project", "repo"])
def test_a_placeholder_in_a_full_command_is_a_load_error_at_both_levels(tmp_path: Path, level: str) -> None:
    if level == "project":
        section = fast_section(full="      commands: [make test, 'run-all {selected}']\n")
        named = r"verification\.tiers\.full\.commands\[1\].*\{selected\}.*only the fast tier"
    else:
        section = fast_section(repo="      tiers:\n        full:\n          commands: ['run-all {selected}']\n")
        named = r"verification\.repos\.org/repo-b\.tiers\.full\.commands\[0\].*\{selected\}.*only the fast tier"

    with pytest.raises(ValueError, match=named):
        load(tmp_path, section)


@pytest.mark.parametrize("level", ["project", "repo"])
def test_a_select_with_no_command_that_holds_the_placeholder_is_a_load_error(tmp_path: Path, level: str) -> None:
    if level == "project":
        section = fast_section(project_fast="      commands: [make lint]\n      select: list-affected\n")
        named = r"verification\.tiers\.fast\.select.*\{selected\}"
    else:
        section = fast_section(
            repo="      tiers:\n        fast:\n          commands: [make lint]\n          select: list-affected\n"
        )
        named = r"verification\.repos\.org/repo-b\.tiers\.fast\.select.*\{selected\}"

    with pytest.raises(ValueError, match=named):
        load(tmp_path, section)


@pytest.mark.parametrize("level", ["project", "repo"])
def test_a_select_timeout_without_a_select_is_a_load_error(tmp_path: Path, level: str) -> None:
    if level == "project":
        section = fast_section(project_fast="      commands: ['check {selected}']\n      select_timeout_seconds: 5\n")
        named = r"verification\.tiers\.fast\.select_timeout_seconds.*verification\.tiers\.fast\.select"
    else:
        section = fast_section(
            repo="      tiers:\n        fast:\n          commands: ['check {selected}']\n"
            "          select_timeout_seconds: 5\n"
        )
        named = (
            r"verification\.repos\.org/repo-b\.tiers\.fast\.select_timeout_seconds.*"
            r"verification\.repos\.org/repo-b\.tiers\.fast\.select"
        )

    with pytest.raises(ValueError, match=named):
        load(tmp_path, section)


@pytest.mark.parametrize(
    ("select", "named"),
    [
        ("'   '", r"verification\.tiers\.fast\.select holds no command"),
        ('"list \'unterminated"', r"verification\.tiers\.fast\.select is not a valid command line"),
    ],
    ids=["blank", "unterminated-quote"],
)
def test_a_select_that_is_not_a_command_line_is_a_load_error(tmp_path: Path, select: str, named: str) -> None:
    section = fast_section(project_fast=f"      commands: ['check {{selected}}']\n      select: {select}\n")

    with pytest.raises(ValueError, match=named):
        load(tmp_path, section)


@pytest.mark.parametrize(
    "command",
    ["check-tool '{selected}'", 'check-tool "{selected}"', "check-tool -- {selected}", "{selected}"],
    ids=["single-quoted", "double-quoted", "after-a-separator", "alone"],
)
def test_a_placeholder_that_is_one_whole_argument_loads_however_it_is_quoted(tmp_path: Path, command: str) -> None:
    section = fast_section(project_fast=f"      commands: [{json.dumps(command)}]\n")

    assert load(tmp_path, section).verification.tiers["fast"].commands == (command,)


def test_a_placeholder_command_with_no_select_loads_because_the_run_falls_back(tmp_path: Path) -> None:
    section = fast_section(project_fast="      commands: ['check {selected}']\n")

    declared = load(tmp_path, section).verification.tiers["fast"]

    assert (declared.commands, declared.select) == (("check {selected}",), None)


SHARE = "suite_wait_warning_share"
CANARY = "canary_every_n_units"


@pytest.mark.parametrize(
    ("key", "value", "loaded"),
    [
        (SHARE, "0.5", 0.5),
        (SHARE, "1", 1.0),
        (SHARE, "0.01", 0.01),
        (CANARY, "1", 1),
        (CANARY, "5", 5),
    ],
    ids=["share-half", "share-one", "share-hundredth", "canary-every-unit", "canary-every-fifth"],
)
def test_the_two_project_settings_load_with_the_kind_of_their_key(
    tmp_path: Path, key: str, value: str, loaded: float
) -> None:
    for enabled in ("true", "false"):
        section = (
            f"verification:\n  enabled: {enabled}\n  tiers:\n    full:\n      commands: [make test]\n  {key}: {value}\n"
        )

        found = getattr(load(tmp_path, section).verification, key)

        assert found == loaded
        assert type(found) is type(loaded)


def test_the_two_project_settings_default_to_none_and_belong_to_the_project_section_only(tmp_path: Path) -> None:
    declared = load(tmp_path, "verification:\n  tiers:\n    full:\n      commands: [make test]\n").verification

    for found in (declared, load(tmp_path, "").verification, config_loader.VerificationConfig()):
        assert (found.suite_wait_warning_share, found.canary_every_n_units) == (None, None)
    effective = {field.name for field in dataclasses.fields(config_loader.EffectiveVerification)}
    per_repo = {field.name for field in dataclasses.fields(config_loader.VerificationRepoConfig)}
    assert {SHARE, CANARY}.isdisjoint(effective | per_repo)
    assert {SHARE, CANARY} <= {field.name for field in dataclasses.fields(config_loader.VerificationConfig)}


@pytest.mark.parametrize(
    ("key", "value"),
    [
        (SHARE, "0"),
        (SHARE, "-0.5"),
        (SHARE, "1.5"),
        (SHARE, "1.01"),
        (SHARE, "half"),
        (SHARE, "true"),
        (CANARY, "0"),
        (CANARY, "-1"),
        (CANARY, "2.5"),
        (CANARY, "'5'"),
        (CANARY, "true"),
    ],
    ids=[
        "share-zero",
        "share-negative",
        "share-over-one",
        "share-just-over-one",
        "share-text",
        "share-boolean",
        "canary-zero",
        "canary-negative",
        "canary-fraction",
        "canary-text",
        "canary-boolean",
    ],
)
def test_the_schema_rejects_a_setting_outside_its_bounds_and_names_the_key(
    tmp_path: Path, key: str, value: str
) -> None:
    with pytest.raises(ValueError, match="failed schema validation") as raised:
        load(tmp_path, f"verification:\n  {key}: {value}\n")

    assert key in str(raised.value)


@pytest.mark.parametrize("key", [SHARE, CANARY])
@pytest.mark.parametrize("place", ["repo-entry", "full-tier", "fast-tier"])
def test_the_schema_rejects_a_project_setting_in_a_repo_entry_or_a_tier(tmp_path: Path, key: str, place: str) -> None:
    value = "0.5" if key == SHARE else "5"
    sections = {
        "repo-entry": f"verification:\n  repos:\n    org/repo-a:\n      {key}: {value}\n",
        "full-tier": f"verification:\n  tiers:\n    full:\n      commands: [make test]\n      {key}: {value}\n",
        "fast-tier": f"verification:\n  tiers:\n    fast:\n      commands: [make lint]\n      {key}: {value}\n",
    }

    with pytest.raises(ValueError, match="failed schema validation"):
        load(tmp_path, sections[place])


@pytest.mark.parametrize(
    "value", [".nan", ".inf", "-.inf"], ids=["share-nan", "share-infinity", "share-minus-infinity"]
)
def test_a_share_that_is_not_a_finite_number_is_refused_and_names_the_key(tmp_path: Path, value: str) -> None:
    with pytest.raises(ValueError) as raised:
        load(tmp_path, f"verification:\n  {SHARE}: {value}\n")

    assert SHARE in str(raised.value)
