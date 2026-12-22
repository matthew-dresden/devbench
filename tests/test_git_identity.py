"""Tests for ``tests/git_identity.py``, the helper that lets git choose a test repository's identity.

Real git in ``tmp_path`` repositories proves the resolved path. Where a case
needs git to report a key as unset, the module's one resolution function is
replaced; no test sets or clears a ``GIT_*`` variable, so the cases behave the
same under the operator's commit guard and on a CI runner with no identity.
Key names come from ``IDENTITY_KEYS`` so this file holds no identity literal
that the ``test_no_hardcoded_git_identity`` meta-test would have to allow.
"""

from __future__ import annotations

import inspect
import os
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import git_identity
import pytest
from git_identity import (
    FALLBACK_EMAIL,
    FALLBACK_NAME,
    IDENTITY_KEYS,
    ensure_identity,
    resolved_identity,
)

pytestmark = pytest.mark.unit

NAME_KEY, EMAIL_KEY = IDENTITY_KEYS
FALLBACK_BY_KEY = {NAME_KEY: FALLBACK_NAME, EMAIL_KEY: FALLBACK_EMAIL}

ResolutionFn = Callable[[Path, str, Mapping[str, str] | None], subprocess.CompletedProcess[str]]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def _init_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init")
    return repo


def _local_identity(repo: Path) -> dict[str, str | None]:
    """Read the identity keys from the repository's own config file only."""
    local: dict[str, str | None] = {}
    for key in IDENTITY_KEYS:
        result = subprocess.run(
            ["git", "-C", str(repo), "config", "--local", "--get", key], capture_output=True, text=True, check=False
        )
        local[key] = result.stdout.strip() if result.returncode == 0 else None
    return local


def _commit_file(repo: Path, message: str) -> None:
    (repo / "file.txt").write_text(message, encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-m", message)


def _completed(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _resolution_reporting_unset(unset: frozenset[str]) -> ResolutionFn:
    """A stand-in for the resolution function: *unset* keys exit 1, every other key resolves."""

    def fake(repo: Path, key: str, env: Mapping[str, str] | None) -> subprocess.CompletedProcess[str]:
        if key in unset:
            return _completed(1)
        return _completed(0, stdout=f"resolved {key}\n")

    return fake


class TestPublicSurface:
    def test_constants_hold_the_documented_values(self) -> None:
        assert FALLBACK_NAME == "Test"
        assert FALLBACK_EMAIL == "test@example.invalid"
        assert IDENTITY_KEYS == ("user.name", "user.email")

    @pytest.mark.parametrize("function", [resolved_identity, ensure_identity])
    def test_functions_take_a_repository_and_an_optional_environment(self, function: Callable[..., object]) -> None:
        parameters = inspect.signature(function).parameters

        assert list(parameters) == ["repo", "env"]
        assert parameters["env"].default is None
        assert parameters["repo"].default is inspect.Parameter.empty


class TestResolvedIdentityWithRealGit:
    def test_every_identity_key_is_reported_and_matches_git_config(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)

        identity = resolved_identity(repo)

        assert tuple(identity) == IDENTITY_KEYS
        for key, value in identity.items():
            direct = subprocess.run(
                ["git", "-C", str(repo), "config", "--get", key], capture_output=True, text=True, check=False
            )
            assert value == (direct.stdout.strip() if direct.returncode == 0 else None)

    def test_a_directory_git_cannot_enter_raises_with_key_repository_and_exit_code(self, tmp_path: Path) -> None:
        missing = tmp_path / "does-not-exist"

        with pytest.raises(RuntimeError) as excinfo:
            resolved_identity(missing)

        message = str(excinfo.value)
        assert f"git config --get {NAME_KEY} failed in {missing} (exit 128)" in message
        assert "does-not-exist" in message.split("): ", 1)[1], "git's stderr must follow the exit code"


class TestResolvedIdentityWithReplacedResolution:
    def test_exit_zero_returns_the_stripped_value_and_exit_one_returns_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake(repo: Path, key: str, env: Mapping[str, str] | None) -> subprocess.CompletedProcess[str]:
            if key == NAME_KEY:
                return _completed(0, stdout="  Resolved Name \n")
            return _completed(1)

        monkeypatch.setattr(git_identity, "_git_config_get", fake)

        assert resolved_identity(Path("unused")) == {NAME_KEY: "Resolved Name", EMAIL_KEY: None}

    @pytest.mark.parametrize("exit_code", [2, 5, 128, 129])
    @pytest.mark.parametrize("failing_key", IDENTITY_KEYS)
    def test_an_exit_code_other_than_zero_or_one_raises_naming_key_repository_and_stderr(
        self, monkeypatch: pytest.MonkeyPatch, failing_key: str, exit_code: int
    ) -> None:
        def fake(repo: Path, key: str, env: Mapping[str, str] | None) -> subprocess.CompletedProcess[str]:
            if key == failing_key:
                return _completed(exit_code, stderr="fatal: config is unreadable\n")
            return _completed(0, stdout="value\n")

        monkeypatch.setattr(git_identity, "_git_config_get", fake)
        repo = Path("some") / "repository"

        with pytest.raises(RuntimeError) as excinfo:
            resolved_identity(repo)

        assert str(excinfo.value) == (
            f"git config --get {failing_key} failed in {repo} (exit {exit_code}): fatal: config is unreadable"
        )

    def test_a_missing_git_binary_propagates_file_not_found(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        def no_git(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            raise FileNotFoundError(2, "No such file or directory", "git")

        monkeypatch.setattr(git_identity.subprocess, "run", no_git)

        with pytest.raises(FileNotFoundError) as excinfo:
            resolved_identity(tmp_path)

        assert excinfo.value.filename == "git"


class TestEnsureIdentityWithRealGit:
    def test_a_key_git_resolves_is_left_unchanged_and_only_an_unresolved_key_gains_the_fallback(
        self, tmp_path: Path
    ) -> None:
        repo = _init_repo(tmp_path)
        before = resolved_identity(repo)

        ensure_identity(repo)

        after = resolved_identity(repo)
        assert after == {key: before[key] or FALLBACK_BY_KEY[key] for key in IDENTITY_KEYS}
        assert _local_identity(repo) == {key: None if before[key] else FALLBACK_BY_KEY[key] for key in IDENTITY_KEYS}

    def test_a_commit_succeeds_and_its_author_is_the_resolved_identity(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        ensure_identity(repo)
        identity = resolved_identity(repo)

        _commit_file(repo, "first")

        assert identity[NAME_KEY] is not None
        assert identity[EMAIL_KEY] is not None
        author = _git(repo, "log", "-1", "--format=%an <%ae>").strip()
        assert author == f"{identity[NAME_KEY]} <{identity[EMAIL_KEY]}>"

    def test_a_second_call_writes_nothing(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        config_file = repo / ".git" / "config"
        ensure_identity(repo)
        after_first = config_file.read_text(encoding="utf-8")

        ensure_identity(repo)

        assert config_file.read_text(encoding="utf-8") == after_first

    def test_a_clone_does_not_inherit_a_local_identity_and_gets_its_own_call(self, tmp_path: Path) -> None:
        source = _init_repo(tmp_path, "source")
        ensure_identity(source)
        _commit_file(source, "seed")
        clone = tmp_path / "clone"
        subprocess.run(["git", "clone", str(source), str(clone)], capture_output=True, text=True, check=True)
        assert _local_identity(clone) == dict.fromkeys(IDENTITY_KEYS), "a clone copies no local identity"

        ensure_identity(clone)
        _commit_file(clone, "from the clone")

        identity = resolved_identity(clone)
        author = _git(clone, "log", "-1", "--format=%an <%ae>").strip()
        assert author == f"{identity[NAME_KEY]} <{identity[EMAIL_KEY]}>"


class TestEnsureIdentityWithReplacedResolution:
    @pytest.mark.parametrize(
        ("unset", "expected_local"),
        [
            pytest.param(
                frozenset({NAME_KEY, EMAIL_KEY}),
                {NAME_KEY: FALLBACK_NAME, EMAIL_KEY: FALLBACK_EMAIL},
                id="both-unset-writes-both",
            ),
            pytest.param(
                frozenset({EMAIL_KEY}),
                {NAME_KEY: None, EMAIL_KEY: FALLBACK_EMAIL},
                id="only-email-unset-writes-only-email",
            ),
            pytest.param(
                frozenset({NAME_KEY}),
                {NAME_KEY: FALLBACK_NAME, EMAIL_KEY: None},
                id="only-name-unset-writes-only-name",
            ),
            pytest.param(
                frozenset(),
                {NAME_KEY: None, EMAIL_KEY: None},
                id="both-resolved-writes-nothing",
            ),
        ],
    )
    def test_the_fallback_is_written_for_exactly_the_unset_keys(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        unset: frozenset[str],
        expected_local: dict[str, str | None],
    ) -> None:
        repo = _init_repo(tmp_path)
        monkeypatch.setattr(git_identity, "_git_config_get", _resolution_reporting_unset(unset))

        ensure_identity(repo)

        assert _local_identity(repo) == expected_local

    def test_the_environment_reaches_every_git_call_the_helper_makes(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        repo = _init_repo(tmp_path)
        env = dict(os.environ)
        read_envs: list[Mapping[str, str] | None] = []
        write_envs: list[object] = []
        unset_both = _resolution_reporting_unset(frozenset(IDENTITY_KEYS))

        def recording_read(repo: Path, key: str, env: Mapping[str, str] | None) -> subprocess.CompletedProcess[str]:
            read_envs.append(env)
            return unset_both(repo, key, env)

        real_run = subprocess.run

        def recording_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            write_envs.append(kwargs.get("env"))
            return real_run(*args, **kwargs)

        monkeypatch.setattr(git_identity, "_git_config_get", recording_read)
        monkeypatch.setattr(git_identity.subprocess, "run", recording_run)

        ensure_identity(repo, env=env)

        assert len(read_envs) == len(IDENTITY_KEYS)
        assert all(seen is env for seen in read_envs)
        assert len(write_envs) == len(IDENTITY_KEYS)
        assert all(seen is env for seen in write_envs)

    def test_a_resolution_failure_writes_nothing_and_propagates(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        repo = _init_repo(tmp_path)
        config_file = repo / ".git" / "config"
        before = config_file.read_text(encoding="utf-8")

        def fake(repo: Path, key: str, env: Mapping[str, str] | None) -> subprocess.CompletedProcess[str]:
            return _completed(128, stderr="fatal: not a git repository")

        monkeypatch.setattr(git_identity, "_git_config_get", fake)

        with pytest.raises(RuntimeError, match="exit 128"):
            ensure_identity(repo)

        assert config_file.read_text(encoding="utf-8") == before

    def test_a_missing_git_binary_propagates_file_not_found(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        def no_git(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            raise FileNotFoundError(2, "No such file or directory", "git")

        monkeypatch.setattr(git_identity.subprocess, "run", no_git)

        with pytest.raises(FileNotFoundError):
            ensure_identity(tmp_path)

    def test_a_failed_fallback_write_raises_instead_of_continuing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(git_identity, "_git_config_get", _resolution_reporting_unset(frozenset({NAME_KEY})))

        with pytest.raises(subprocess.CalledProcessError):
            ensure_identity(tmp_path / "does-not-exist")
