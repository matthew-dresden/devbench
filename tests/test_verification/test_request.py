"""One function builds the request every consumer of a record makes, and the command line wrapper keeps its text.

``run-verification``, ``run-tests``, ``read-unit`` and the check that git operations run before a commit all ask for the
same request, so they all ask the one builder in ``devbench.verification.request``. The command line module passes its
own names to it, so a test that patches those names still steers it.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from pathlib import Path

import pytest

from devbench import cli, log_setup
from devbench.backlog.work_unit import WorkUnit
from devbench.config_loader import RuntimeConfig, VerificationConfig, VerificationRepoConfig, VerificationTierConfig
from devbench.constants import DEFAULT_LOG_FILENAME, DEFAULT_LOG_SUBDIR
from devbench.verification.request import build_request
from devbench.verification.service import VerificationRequest

REPO = "org/repo"
UNIT = "EX-F1-S1-T1"
DEFAULT_TIMEOUT = 17
PROJECT_TIER = VerificationTierConfig(commands=("true", "make check"))
OVERRIDE = VerificationRepoConfig(
    tiers={"full": VerificationTierConfig(commands=("make all",), timeout_seconds=7)},
    key_files=("pins.txt",),
    exclude=("out/**",),
)


def runtime_config(
    *,
    enabled: bool = True,
    tiers: dict[str, VerificationTierConfig] | None = None,
    repo: VerificationRepoConfig | None = None,
) -> RuntimeConfig:
    section = VerificationConfig(
        enabled=enabled,
        tiers={"full": PROJECT_TIER} if tiers is None else tiers,
        key_files=("uv.lock",),
        exclude=("docs/**",),
        repos={} if repo is None else {REPO: repo},
    )
    return dataclasses.replace(cli.RUNTIME_CONFIG, verification=section)


def build(
    config: RuntimeConfig,
    repo_path: Path,
    workspace: Path,
    *,
    log_file: Callable[[], Path],
    no_cache: bool = False,
    tier: str = "full",
) -> VerificationRequest | str:
    return build_request(
        UNIT,
        REPO,
        repo_path,
        tier=tier,
        no_cache=no_cache,
        runtime_config=config,
        workspace_root=workspace,
        backlog_root=workspace / "backlog",
        backlog_index=workspace / "BACKLOG.md",
        log_file=log_file,
        default_timeout_seconds=DEFAULT_TIMEOUT,
    )


def bind_cli_names(monkeypatch: pytest.MonkeyPatch, config: RuntimeConfig, workspace: Path, log: Path) -> None:
    monkeypatch.setattr(cli, "RUNTIME_CONFIG", config)
    monkeypatch.setattr(cli, "WORKSPACE_ROOT", workspace)
    monkeypatch.setattr(cli, "BACKLOG_ROOT", workspace / "backlog")
    monkeypatch.setattr(cli, "BACKLOG_INDEX", workspace / "BACKLOG.md")
    monkeypatch.setattr(cli, "TEST_TIMEOUT", DEFAULT_TIMEOUT)
    monkeypatch.setattr(cli, "_resolve_log_file_path", lambda: log)


@pytest.mark.parametrize("repo_override", [None, OVERRIDE], ids=["project-settings", "per-repo-override"])
def test_the_cli_builder_and_build_request_make_equal_requests(
    monkeypatch: pytest.MonkeyPatch,
    tmp_repo_dir: Path,
    tmp_path: Path,
    sample_work_unit: WorkUnit,
    repo_override: VerificationRepoConfig | None,
) -> None:
    config = runtime_config(repo=repo_override)
    workspace, log = tmp_path / "workspace", tmp_path / "workspace" / "orchestrator.log"
    bind_cli_names(monkeypatch, config, workspace, log)
    unit = dataclasses.replace(sample_work_unit, id=UNIT)

    shared = build(config, tmp_repo_dir, workspace, log_file=lambda: log, no_cache=True)
    wrapped = cli._build_verification_request(unit, REPO, tmp_repo_dir, tier="full", no_cache=True)

    assert shared == wrapped
    assert isinstance(shared, VerificationRequest)
    expected_commands = ("make all",) if repo_override else PROJECT_TIER.commands
    assert (shared.repo, shared.tier, shared.unit_id, shared.no_cache) == (REPO, "full", UNIT, True)
    assert (shared.checkout_path, shared.toplevel) == (tmp_repo_dir, tmp_repo_dir.resolve())
    assert (shared.commands, shared.owned_paths) == (expected_commands, ())
    assert shared.key_files == (("pins.txt",) if repo_override else ("uv.lock",))
    assert shared.exclude == (("out/**",) if repo_override else ("docs/**",))
    assert shared.timeout_seconds == (7 if repo_override else DEFAULT_TIMEOUT)


def test_the_request_does_not_skip_the_cache_unless_asked(tmp_repo_dir: Path, tmp_path: Path) -> None:
    request = build(runtime_config(), tmp_repo_dir, tmp_path, log_file=lambda: tmp_path / "orchestrator.log")

    assert isinstance(request, VerificationRequest)
    assert request.no_cache is False


def test_each_refusal_text_is_the_text_the_cli_builder_always_gave(
    monkeypatch: pytest.MonkeyPatch, tmp_repo_dir: Path, tmp_path: Path, sample_work_unit: WorkUnit
) -> None:
    workspace, log = tmp_path / "workspace", tmp_path / "workspace" / "orchestrator.log"
    unit = dataclasses.replace(sample_work_unit, id=UNIT)
    not_a_repository = tmp_path / "plain"
    not_a_repository.mkdir()
    cases = {
        "not-enabled": (runtime_config(enabled=False), tmp_repo_dir, f"verification is not enabled for {REPO}"),
        "tier-not-declared": (
            runtime_config(tiers={}),
            tmp_repo_dir,
            f"verification tier 'full' is not declared for {REPO}",
        ),
        "toplevel-not-resolved": (runtime_config(), not_a_repository, "git rev-parse --show-toplevel failed in "),
    }

    for config, repo_path, text in cases.values():
        bind_cli_names(monkeypatch, config, workspace, log)
        shared = build(config, repo_path, workspace, log_file=lambda: log)
        wrapped = cli._build_verification_request(unit, REPO, repo_path, tier="full", no_cache=False)

        assert isinstance(shared, str)
        assert shared.startswith(text)
        assert wrapped == shared


def test_the_log_path_is_asked_for_only_after_the_enabled_and_tier_checks(tmp_repo_dir: Path, tmp_path: Path) -> None:
    asked: list[str] = []

    def log_file() -> Path:
        asked.append("asked")
        return tmp_path / "orchestrator.log"

    disabled = build(runtime_config(enabled=False), tmp_repo_dir, tmp_path, log_file=log_file)
    undeclared = build(runtime_config(tiers={}), tmp_repo_dir, tmp_path, log_file=log_file)

    assert isinstance(disabled, str)
    assert isinstance(undeclared, str)
    assert asked == []
    assert isinstance(build(runtime_config(), tmp_repo_dir, tmp_path, log_file=log_file), VerificationRequest)
    assert asked == ["asked"]


@pytest.mark.parametrize("case", ["explicit-variable", "relative-log-file", "absolute-log-file", "default"])
def test_the_log_resolvers_of_cli_and_log_setup_agree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    explicit, absolute = tmp_path / "explicit.log", tmp_path / "elsewhere" / "orchestrator.log"
    configured = {"relative-log-file": "logs/orch.log", "absolute-log-file": str(absolute)}.get(case)
    expected = {
        "explicit-variable": explicit,
        "relative-log-file": cli.WORKSPACE_ROOT / "logs" / "orch.log",
        "absolute-log-file": absolute,
        "default": cli.WORKSPACE_ROOT / DEFAULT_LOG_SUBDIR / DEFAULT_LOG_FILENAME,
    }[case]
    config = dataclasses.replace(cli.RUNTIME_CONFIG, log_file=configured)
    monkeypatch.setattr(cli, "RUNTIME_CONFIG", config)
    monkeypatch.setattr("devbench.config.RUNTIME_CONFIG", config)
    if case == "explicit-variable":
        monkeypatch.setenv("DEVBENCH_LOG_FILE", str(explicit))
    else:
        monkeypatch.delenv("DEVBENCH_LOG_FILE", raising=False)

    assert cli._resolve_log_file_path() == expected
    assert log_setup._resolve_log_file() == expected


def test_a_workspace_root_checkout_owns_the_devbench_paths(tmp_repo_dir: Path) -> None:
    log = tmp_repo_dir / "logs" / "orchestrator.log"

    request = build(runtime_config(), tmp_repo_dir, tmp_repo_dir, log_file=lambda: log)

    assert isinstance(request, VerificationRequest)
    assert request.owned_paths == (
        ".devbench",
        ".devbench-worktrees",
        "hook-logs.jsonl",
        "logs/orchestrator.log",
        "BACKLOG.md",
        "backlog",
    )
