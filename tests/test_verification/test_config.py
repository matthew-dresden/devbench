"""The ``verification`` config section: schema, load-time checks, per-repo overrides and the off default."""

from __future__ import annotations

import copy
import textwrap
from pathlib import Path

import pytest

from devbench import config_loader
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


def tier(commands: tuple[str, ...], timeout_seconds: int | None = None) -> config_loader.VerificationTierConfig:
    return config_loader.VerificationTierConfig(commands=commands, timeout_seconds=timeout_seconds)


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
        "verification:\n  escalate_paths: ['src/**']\n",
        "verification:\n  canary_every_n_units: 3\n",
        "verification:\n  tiers:\n    bogus:\n      commands: [make test]\n",
        "verification:\n  tiers:\n    full:\n      commands: [make test]\n      bogus: 1\n",
        "verification:\n  tiers:\n    fast:\n      commands: [make lint]\n      select: make selected\n",
        "verification:\n  repos:\n    org/repo-a:\n      bogus: 1\n",
        "verification:\n  repos:\n    no-slash:\n      enabled: true\n",
        "verification:\n  repos:\n    org/repo-a:\n      tiers:\n        bogus:\n          commands: [make test]\n",
        "verification:\n  repos:\n    org/repo-a:\n      tiers:\n        full:\n          commands: [make test]\n"
        "          bogus: 1\n",
        "verification:\n  repos:\n    org/repo-a:\n      repos: {}\n",
    ],
    ids=[
        "section",
        "select-before-its-phase",
        "escalate-paths-before-its-phase",
        "canary-before-its-phase",
        "tier-name",
        "tier-key",
        "fast-tier-select",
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
