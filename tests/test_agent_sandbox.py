"""Tests for the agent sandbox policy builder, the per-run directory, the preflight and the refusal helpers."""

from __future__ import annotations

import json
import logging
import re
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

from devbench import agent_sandbox
from devbench.constants import (
    AGENT_DOCKER_CONFIG_DIR_NAME,
    AGENT_SANDBOX_POLICY_HASH_LENGTH,
    AGENT_SANDBOX_PROBE_TIMEOUT_SECONDS,
    AGENT_SANDBOX_TRIAL_ARGS,
)

DARWIN = "Darwin"
LINUX = "Linux"
PLATFORMS = [DARWIN, LINUX]

_FAKE_BWRAP_ERROR = "bwrap: setting up uid map: Permission denied"


def _paths(tmp_path: Path) -> dict[str, Any]:
    """Synthetic inputs for the builder: a temporary home, a workspace with one checkout and a broker run directory."""
    home = tmp_path.resolve() / "home"
    workspace = tmp_path.resolve() / "work"
    state = home / ".local" / "state" / "devbench"
    return {
        "home": home,
        "workspace": workspace,
        "checkout": workspace / "repo-a",
        "run_dir": state / "run" / "abc",
        "staging_root": state / "push-staging" / "abc",
        "token_file": home / "secrets" / "gh_token",
        "runtime_dir": tmp_path.resolve() / "runtime",
    }


def _environment(tmp_path: Path, **extra: str) -> dict[str, str]:
    """The environment :func:`_policy` reads: the runtime directory and the token file, plus *extra*."""
    layout = _paths(tmp_path)
    return {
        "XDG_RUNTIME_DIR": str(layout["runtime_dir"]),
        "DEVBENCH_GH_TOKEN_FILE": str(layout["token_file"]),
        **extra,
    }


def _policy(tmp_path: Path, system: str, **overrides: Any) -> dict[str, Any]:
    layout = _paths(tmp_path)
    arguments: dict[str, Any] = {
        "system": system,
        "home": layout["home"],
        "env": _environment(tmp_path),
        "workspace_root": layout["workspace"],
        "checkouts": [layout["checkout"]],
        "temp_dir": tmp_path.resolve() / "tmp",
        "allow_write": [str(tmp_path.resolve() / "extra")],
        "staging_root": layout["staging_root"],
        "run_dir": layout["run_dir"],
        "broker_socket": layout["run_dir"] / "broker.sock",
        "denied_env_names": ["GH_TOKEN", "VSCODE_GIT_ASKPASS_MAIN"],
    }
    arguments.update(overrides)
    return agent_sandbox.build_policy(**arguments)


def _expected(tmp_path: Path, system: str) -> dict[str, Any]:
    """The whole expected policy, written out from the inputs of :func:`_policy` and the FR-16 table."""
    layout = _paths(tmp_path)
    home = f"{layout['home']}"
    run_dir = f"{layout['run_dir']}"
    deny_read = [
        f"{layout['token_file']}",
        f"{home}/.config/gh",
        f"{home}/.git-credentials",
        f"{home}/.config/git/credentials",
        f"{home}/.netrc",
        f"{home}/.ssh",
        f"{home}/.gcm",
        f"{home}/.docker/config.json",
        f"{home}/.local/share/gh",
        f"{home}/Library/Keychains",
        f"{layout['runtime_dir']}",
        *dict.fromkeys(str(Path(socket).resolve()) for socket in ("/var/run/docker.sock", "/run/docker.sock")),
        f"{home}/.docker/run",
        f"{home}/.colima",
        f"{home}/.orbstack/run",
        f"{home}/.rd",
        f"{home}/.git-credential-cache",
        f"{home}/.cache/git/credential",
    ]
    deny_write = [
        f"{layout['staging_root']}",
        run_dir,
        f"{layout['workspace']}/backlog/config/gitleaks.toml",
        f"{home}/.gitconfig",
        f"{home}/.config/git/config",
    ]
    root = f"{tmp_path.resolve()}"
    allow_write = [
        f"{layout['workspace']}",
        f"{layout['checkout']}",
        f"{root}/tmp",
        f"{home}/.cache",
        f"{home}/.local/share/uv",
        f"{home}/.npm",
        f"{home}/.asdf",
        f"{home}/go",
        f"{home}/.cargo",
        f"{root}/extra",
    ]
    network: dict[str, Any] = {"deniedDomains": ["api.github.com", "uploads.github.com"]}
    if system == DARWIN:
        network["allowUnixSockets"] = [f"{run_dir}/broker.sock", f"{run_dir}/docker.sock"]
    else:
        network["allowAllUnixSockets"] = True
    permission_rules: list[str] = []
    for path in deny_read:
        permission_rules.extend([f"Read(/{path})", f"Read(/{path}/**)"])
    permission_rules.append("Read(//proc/**)")
    for path in [*deny_read, *deny_write]:
        permission_rules.extend([f"Edit(/{path})", f"Edit(/{path}/**)"])
    return {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "excludedCommands": [],
            "network": network,
            "filesystem": {"denyRead": deny_read, "allowWrite": allow_write, "denyWrite": deny_write},
            "credentials": {
                "envVars": [
                    {"name": "GH_TOKEN", "mode": "deny"},
                    {"name": "VSCODE_GIT_ASKPASS_MAIN", "mode": "deny"},
                ]
            },
        },
        "permissions": {"deny": permission_rules},
    }


def _walk_keys(value: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(value, dict):
        for key, inner in value.items():
            keys.add(key)
            keys |= _walk_keys(inner)
    elif isinstance(value, list):
        for item in value:
            keys |= _walk_keys(item)
    return keys


class TestThePolicyShape:
    @pytest.mark.unit
    @pytest.mark.parametrize("system", PLATFORMS)
    def test_the_policy_is_the_whole_fr_16_table_for_each_platform(self, tmp_path: Path, system: str) -> None:
        assert _policy(tmp_path, system) == _expected(tmp_path, system)

    @pytest.mark.unit
    @pytest.mark.parametrize("system", PLATFORMS)
    def test_the_sandbox_cannot_be_escaped_or_skipped(self, tmp_path: Path, system: str) -> None:
        sandbox = _policy(tmp_path, system)["sandbox"]
        assert sandbox["enabled"] is True
        assert sandbox["failIfUnavailable"] is True
        assert sandbox["allowUnsandboxedCommands"] is False
        assert sandbox["excludedCommands"] == []

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "forbidden",
        ["enableWeakerNestedSandbox", "disabled", "allowedDomains", "strictAllowlist", "allowMachLookup"],
    )
    @pytest.mark.parametrize("system", PLATFORMS)
    def test_no_key_that_weakens_the_sandbox_appears_at_any_depth(
        self, tmp_path: Path, system: str, forbidden: str
    ) -> None:
        assert forbidden not in _walk_keys(_policy(tmp_path, system))

    @pytest.mark.unit
    @pytest.mark.parametrize("system", PLATFORMS)
    def test_only_the_keys_of_the_table_appear(self, tmp_path: Path, system: str) -> None:
        allowed = {
            "sandbox",
            "enabled",
            "failIfUnavailable",
            "allowUnsandboxedCommands",
            "excludedCommands",
            "network",
            "deniedDomains",
            "allowUnixSockets",
            "allowAllUnixSockets",
            "filesystem",
            "denyRead",
            "allowWrite",
            "denyWrite",
            "credentials",
            "envVars",
            "name",
            "mode",
            "permissions",
            "deny",
        }
        assert _walk_keys(_policy(tmp_path, system)) <= allowed

    @pytest.mark.unit
    @pytest.mark.parametrize("system", PLATFORMS)
    def test_every_path_is_emitted_resolved_through_its_links_in_the_sandbox_lists_and_the_rules(
        self, tmp_path: Path, system: str
    ) -> None:
        """``bwrap`` cannot bind behind an absolute link (``/var/run`` to ``/run`` made ``/var/run/docker.sock`` stop
        every session on a Docker host), so a hidden folder under a linked ``~/.config`` and a linked workspace are
        emitted by their real paths, in the lists and in the rules."""
        layout = _paths(tmp_path)
        real_config = tmp_path.resolve() / "dotfiles" / "config"
        real_config.mkdir(parents=True)
        layout["home"].mkdir(parents=True)
        (layout["home"] / ".config").symlink_to(real_config)
        real_work = tmp_path.resolve() / "disk" / "work"
        real_work.mkdir(parents=True)
        layout["workspace"].symlink_to(real_work)

        policy = _policy(tmp_path, system)

        filesystem = policy["sandbox"]["filesystem"]
        assert str(real_config / "gh") in filesystem["denyRead"]
        assert str(layout["home"] / ".config" / "gh") not in filesystem["denyRead"]
        assert str(real_work) in filesystem["allowWrite"]
        assert str(layout["workspace"]) not in filesystem["allowWrite"]
        assert str(real_work / "backlog" / "config" / "gitleaks.toml") in filesystem["denyWrite"]
        rules = policy["permissions"]["deny"]
        assert f"Read(/{real_config}/gh)" in rules
        assert f"Edit(/{real_work}/backlog/config/gitleaks.toml)" in rules
        assert not [rule for rule in rules if str(layout["home"] / ".config") in rule]

    @pytest.mark.unit
    def test_macos_lists_only_the_broker_and_docker_sockets_and_linux_allows_all_of_them(self, tmp_path: Path) -> None:
        darwin = _policy(tmp_path, DARWIN)["sandbox"]["network"]
        linux = _policy(tmp_path, LINUX)["sandbox"]["network"]
        run_dir = _paths(tmp_path)["run_dir"]
        assert darwin["allowUnixSockets"] == [str(run_dir / "broker.sock"), str(run_dir / "docker.sock")]
        assert "allowAllUnixSockets" not in darwin
        assert linux["allowAllUnixSockets"] is True
        assert "allowUnixSockets" not in linux

    @pytest.mark.unit
    def test_without_a_broker_macos_lists_no_socket(self, tmp_path: Path) -> None:
        network = _policy(tmp_path, DARWIN, broker_socket=None)["sandbox"]["network"]
        assert network["allowUnixSockets"] == []

    @pytest.mark.unit
    def test_a_named_session_socket_is_the_one_listed(self, tmp_path: Path) -> None:
        run_dir = _paths(tmp_path)["run_dir"]
        network = _policy(tmp_path, DARWIN, broker_socket=run_dir / "broker-1a2b3c4d.sock")["sandbox"]["network"]
        assert network["allowUnixSockets"] == [str(run_dir / "broker-1a2b3c4d.sock"), str(run_dir / "docker.sock")]


class TestTheHiddenPaths:
    @pytest.mark.unit
    def test_the_hidden_list_is_the_fr_16_list_in_spec_order(self, tmp_path: Path) -> None:
        """The FR-16 list, then the credential cache directories."""
        layout = _paths(tmp_path)
        home = f"{layout['home']}"
        env = _environment(tmp_path)
        assert [str(path) for path in agent_sandbox.hidden_read_paths(layout["home"], env)] == [
            f"{layout['token_file']}",
            f"{home}/.config/gh",
            f"{home}/.git-credentials",
            f"{home}/.config/git/credentials",
            f"{home}/.netrc",
            f"{home}/.ssh",
            f"{home}/.gcm",
            f"{home}/.docker/config.json",
            f"{home}/.local/share/gh",
            f"{home}/Library/Keychains",
            f"{layout['runtime_dir']}",
            "/var/run/docker.sock",
            "/run/docker.sock",
            f"{home}/.docker/run",
            f"{home}/.colima",
            f"{home}/.orbstack/run",
            f"{home}/.rd",
            f"{home}/.git-credential-cache",
            f"{home}/.cache/git/credential",
        ]

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("cache_home", "expected_extra"),
        [
            pytest.param("absolute", True, id="absolute-and-different-from-the-default"),
            pytest.param(None, False, id="unset"),
            pytest.param("", False, id="empty"),
            pytest.param("cache", False, id="relative"),
            pytest.param("default", False, id="equal-to-the-default-so-listed-once"),
        ],
    )
    def test_a_cache_home_that_is_absolute_adds_its_credential_directory(
        self, tmp_path: Path, cache_home: str | None, expected_extra: bool
    ) -> None:
        layout = _paths(tmp_path)
        home = layout["home"]
        base = agent_sandbox.hidden_read_paths(home, _environment(tmp_path))
        xdg = tmp_path.resolve() / "xdg-cache"
        values = {"absolute": str(xdg), "default": str(home / ".cache")}
        extra = {} if cache_home is None else {"XDG_CACHE_HOME": values.get(cache_home, cache_home)}
        listed = agent_sandbox.hidden_read_paths(home, _environment(tmp_path, **extra))
        assert listed == ([*base, xdg / "git" / "credential"] if expected_extra else base)
        assert listed.count(home / ".cache" / "git" / "credential") == 1

    @pytest.mark.unit
    @pytest.mark.parametrize("variable", ["SSH_AUTH_SOCK", "REMOTE_CONTAINERS_IPC", "VSCODE_GIT_IPC_HANDLE"])
    def test_a_socket_named_by_a_credential_variable_is_hidden_when_it_is_absolute(
        self, tmp_path: Path, variable: str
    ) -> None:
        layout = _paths(tmp_path)
        home = layout["home"]
        base = agent_sandbox.hidden_read_paths(home, _environment(tmp_path))
        outside = tmp_path.resolve() / "sockets" / "agent.sock"
        # The path of the variable follows the cache entries and is hidden once.
        assert agent_sandbox.hidden_read_paths(home, _environment(tmp_path, **{variable: str(outside)})) == [
            *base,
            outside,
        ]
        # An unset, empty or relative value adds nothing: an empty path would hide the working directory.
        for value in ("", "agent.sock", "sockets/agent.sock"):
            assert agent_sandbox.hidden_read_paths(home, _environment(tmp_path, **{variable: value})) == base
        assert agent_sandbox.hidden_read_paths(home, _environment(tmp_path)) == base
        # A socket inside a directory the list already hides is hidden by that entry.
        inside_runtime = layout["runtime_dir"] / "keyring" / "agent.sock"
        assert agent_sandbox.hidden_read_paths(home, _environment(tmp_path, **{variable: str(inside_runtime)})) == base
        # A path equal to an entry is listed once.
        equal = home / ".rd"
        listed = agent_sandbox.hidden_read_paths(home, _environment(tmp_path, **{variable: str(equal)}))
        assert listed == base
        assert listed.count(equal) == 1

    @pytest.mark.unit
    def test_the_sockets_of_two_credential_variables_are_both_hidden_in_the_order_of_the_constant(
        self, tmp_path: Path
    ) -> None:
        home = _paths(tmp_path)["home"]
        sockets = tmp_path.resolve() / "sockets"
        base = agent_sandbox.hidden_read_paths(home, _environment(tmp_path))
        reversed_variables = {
            "VSCODE_GIT_IPC_HANDLE": str(sockets / "git.sock"),
            "SSH_AUTH_SOCK": str(sockets / "agent.sock"),
        }
        listed = agent_sandbox.hidden_read_paths(home, _environment(tmp_path, **reversed_variables))
        assert listed == [*base, sockets / "agent.sock", sockets / "git.sock"]

    @pytest.mark.unit
    def test_the_socket_variables_are_read_from_the_mapping_given_and_not_the_process_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _paths(tmp_path)["home"]
        before = agent_sandbox.hidden_read_paths(home, {})
        for variable in ("SSH_AUTH_SOCK", "REMOTE_CONTAINERS_IPC", "VSCODE_GIT_IPC_HANDLE", "XDG_CACHE_HOME"):
            monkeypatch.setenv(variable, str(tmp_path.resolve() / "elsewhere" / variable))
        assert agent_sandbox.hidden_read_paths(home, {}) == before

    @pytest.mark.unit
    def test_the_token_file_defaults_to_the_name_in_the_home_directory(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        assert agent_sandbox.hidden_read_paths(home, {})[0] == home / ".gh_token_env"

    @pytest.mark.unit
    def test_an_empty_token_file_variable_means_the_default(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        assert agent_sandbox.hidden_read_paths(home, {"DEVBENCH_GH_TOKEN_FILE": ""})[0] == home / ".gh_token_env"

    @pytest.mark.unit
    def test_a_token_file_that_is_a_link_is_listed_by_its_target(self, tmp_path: Path) -> None:
        target = tmp_path.resolve() / "real-token"
        target.write_text("x", encoding="utf-8")
        link = tmp_path.resolve() / "link-token"
        link.symlink_to(target)
        first = agent_sandbox.hidden_read_paths(tmp_path.resolve(), {"DEVBENCH_GH_TOKEN_FILE": str(link)})[0]
        assert first == target

    @pytest.mark.unit
    @pytest.mark.parametrize("runtime_dir", [None, "", "relative/run"])
    def test_an_unset_empty_or_relative_runtime_directory_is_omitted(
        self, tmp_path: Path, runtime_dir: str | None
    ) -> None:
        """An empty path would deny the working directory."""
        env = {} if runtime_dir is None else {"XDG_RUNTIME_DIR": runtime_dir}
        listed = [str(path) for path in agent_sandbox.hidden_read_paths(tmp_path.resolve(), env)]
        assert len(listed) == 18
        assert "" not in listed
        assert "." not in listed
        assert all(Path(path).is_absolute() for path in listed)

    @pytest.mark.unit
    @pytest.mark.parametrize("system", PLATFORMS)
    def test_every_path_in_every_list_is_absolute_and_appears_once(self, tmp_path: Path, system: str) -> None:
        sandbox = _policy(tmp_path, system, allow_write=[])["sandbox"]
        for name in ("denyRead", "allowWrite", "denyWrite"):
            listed = sandbox["filesystem"][name]
            assert all(Path(path).is_absolute() for path in listed), name
            assert not any(path.startswith("~") for path in listed), name
            assert len(listed) == len(set(listed)), name

    @pytest.mark.unit
    def test_a_repeated_checkout_or_allowed_path_is_listed_once(self, tmp_path: Path) -> None:
        layout = _paths(tmp_path)
        policy = _policy(
            tmp_path,
            LINUX,
            checkouts=[layout["checkout"], layout["checkout"], layout["workspace"]],
            allow_write=[str(layout["checkout"])],
        )
        allow_write = policy["sandbox"]["filesystem"]["allowWrite"]
        assert allow_write.count(str(layout["checkout"])) == 1
        assert allow_write.count(str(layout["workspace"])) == 1

    @pytest.mark.unit
    def test_a_relative_input_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="absolute"):
            _policy(tmp_path, LINUX, checkouts=[Path("relative-checkout")])


class TestThePermissionRules:
    @pytest.mark.unit
    @pytest.mark.parametrize("system", PLATFORMS)
    def test_permission_rules_use_the_double_slash_form_and_sandbox_lists_the_single_slash_form(
        self, tmp_path: Path, system: str
    ) -> None:
        policy = _policy(tmp_path, system)
        deny_read = policy["sandbox"]["filesystem"]["denyRead"]
        deny_write = policy["sandbox"]["filesystem"]["denyWrite"]
        rules = policy["permissions"]["deny"]
        for path in deny_read:
            assert f"Read(/{path})" in rules
            assert f"Read(/{path}/**)" in rules
        for path in [*deny_read, *deny_write]:
            assert f"Edit(/{path})" in rules
            assert f"Edit(/{path}/**)" in rules
        assert all(path.startswith("/") and not path.startswith("//") for path in deny_read + deny_write)
        assert all(rule.startswith(("Read(//", "Edit(//")) for rule in rules), (
            "every rule names an absolute path with the double slash"
        )

    @pytest.mark.unit
    def test_the_environment_of_another_process_cannot_be_read_with_the_file_tools(self, tmp_path: Path) -> None:
        rules = _policy(tmp_path, LINUX)["permissions"]["deny"]
        assert rules.count("Read(//proc/**)") == 1
        assert len([rule for rule in rules if rule.startswith("Read(//proc")]) == 1
        assert not [rule for rule in rules if "/proc/" in rule and "environ" in rule]

    @pytest.mark.unit
    def test_no_rule_allows_anything(self, tmp_path: Path) -> None:
        policy = _policy(tmp_path, LINUX)
        assert set(policy["permissions"]) == {"deny"}


class TestTheCredentialVariables:
    @pytest.mark.unit
    def test_one_deny_entry_per_name_given_and_none_invented(self, tmp_path: Path) -> None:
        names = ["GH_TOKEN", "GITHUB_TOKEN", "VSCODE_GIT_ASKPASS_NODE"]
        entries = _policy(tmp_path, LINUX, denied_env_names=names)["sandbox"]["credentials"]["envVars"]
        assert entries == [{"name": name, "mode": "deny"} for name in names]

    @pytest.mark.unit
    def test_no_names_given_means_an_empty_list(self, tmp_path: Path) -> None:
        assert _policy(tmp_path, LINUX, denied_env_names=[])["sandbox"]["credentials"]["envVars"] == []


class TestTheWritesAndTheRefusal:
    @pytest.mark.unit
    def test_writes_are_the_workspace_each_checkout_the_temp_dir_the_caches_and_the_allowed_paths_in_order(
        self, tmp_path: Path
    ) -> None:
        allow_write = _policy(tmp_path, LINUX)["sandbox"]["filesystem"]["allowWrite"]
        root = tmp_path.resolve()
        home = root / "home"
        assert allow_write == [
            str(root / "work"),
            str(root / "work" / "repo-a"),
            str(root / "tmp"),
            str(home / ".cache"),
            str(home / ".local" / "share" / "uv"),
            str(home / ".npm"),
            str(home / ".asdf"),
            str(home / "go"),
            str(home / ".cargo"),
            str(root / "extra"),
        ]

    @pytest.mark.unit
    def test_the_denied_writes_are_the_staging_root_the_run_directory_the_rules_file_and_the_git_config(
        self, tmp_path: Path
    ) -> None:
        layout = _paths(tmp_path)
        deny_write = _policy(tmp_path, LINUX)["sandbox"]["filesystem"]["denyWrite"]
        assert deny_write == [
            str(layout["staging_root"]),
            str(layout["run_dir"]),
            str(layout["workspace"] / "backlog" / "config" / "gitleaks.toml"),
            str(layout["home"] / ".gitconfig"),
            str(layout["home"] / ".config" / "git" / "config"),
        ]

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("config_home", "expected_extra"),
        [
            pytest.param("absolute", True, id="absolute-and-different-from-the-default"),
            pytest.param(None, False, id="unset"),
            pytest.param("", False, id="empty"),
            pytest.param("config", False, id="relative"),
            pytest.param("default", False, id="equal-to-the-default-so-listed-once"),
        ],
    )
    def test_an_absolute_config_home_adds_its_git_configuration_file(
        self, tmp_path: Path, config_home: str | None, expected_extra: bool
    ) -> None:
        home = _paths(tmp_path)["home"]
        xdg = tmp_path.resolve() / "xdg-config"
        values = {"absolute": str(xdg), "default": str(home / ".config")}
        extra = {} if config_home is None else {"XDG_CONFIG_HOME": values.get(config_home, config_home)}
        env = _environment(tmp_path, **extra)
        files = [home / ".gitconfig", home / ".config" / "git" / "config"]
        expected = [*files, xdg / "git" / "config"] if expected_extra else files
        assert agent_sandbox.git_config_files(home, env) == expected
        policy = _policy(tmp_path, LINUX, env=env)
        assert policy["sandbox"]["filesystem"]["denyWrite"][3:] == [str(path) for path in expected]
        rules = policy["permissions"]["deny"]
        for path in expected:
            assert rules.count(f"Edit(/{path})") == 1
            assert rules.count(f"Edit(/{path}/**)") == 1
        if expected_extra:
            assert agent_sandbox.refused_overlap(xdg / "git" / "config", home, env) == xdg / "git" / "config"

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "relative",
        [
            ".config/gh",
            ".config/gh/hosts.yml",
            ".ssh",
            ".gitconfig",
            ".config/git/config",
            ".config/git",
            ".git-credential-cache",
            ".cache/git/credential",
            "secrets/gh_token",
            ".local/state/devbench",
            ".local/state/devbench/push-staging/abc/repo.git",
            ".local/state/devbench/run/abc",
        ],
    )
    def test_the_policy_refuses_an_allowed_path_that_overlaps_a_protected_one(
        self, tmp_path: Path, relative: str
    ) -> None:
        offender = str(_paths(tmp_path)["home"] / relative)
        with pytest.raises(ValueError, match="overlaps") as raised:
            _policy(tmp_path, LINUX, allow_write=[offender])
        assert offender in str(raised.value)

    @pytest.mark.unit
    def test_on_darwin_the_policy_refuses_a_path_that_differs_from_a_protected_one_only_in_case(
        self, tmp_path: Path
    ) -> None:
        offender = str(_paths(tmp_path)["home"] / ".SSH" / "keys")
        with pytest.raises(ValueError, match="overlaps the protected path") as raised:
            _policy(tmp_path, DARWIN, allow_write=[offender])
        assert offender in str(raised.value)

    @pytest.mark.unit
    def test_on_linux_the_policy_accepts_a_path_that_differs_from_a_protected_one_only_in_case(
        self, tmp_path: Path
    ) -> None:
        offender = str(_paths(tmp_path)["home"] / ".SSH" / "keys")
        policy = _policy(tmp_path, LINUX, allow_write=[offender])
        assert offender in policy["sandbox"]["filesystem"]["allowWrite"]

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("variable", "offender"),
        [
            pytest.param(
                "XDG_CONFIG_HOME", "xdg-config/git/config", id="the-git-configuration-file-of-the-config-home"
            ),
            pytest.param("XDG_CACHE_HOME", "xdg-cache/git/credential", id="the-cache-directory-of-the-cache-home"),
            pytest.param("SSH_AUTH_SOCK", "sockets", id="the-directory-that-holds-the-ssh-agent-socket"),
            pytest.param("REMOTE_CONTAINERS_IPC", "sockets", id="the-directory-that-holds-the-forwarded-socket"),
            pytest.param("VSCODE_GIT_IPC_HANDLE", "sockets", id="the-directory-that-holds-the-editor-socket"),
        ],
    )
    def test_the_policy_refuses_a_path_over_a_location_that_a_variable_names(
        self, tmp_path: Path, variable: str, offender: str
    ) -> None:
        root = tmp_path.resolve()
        values = {
            "XDG_CONFIG_HOME": str(root / "xdg-config"),
            "XDG_CACHE_HOME": str(root / "xdg-cache"),
            "SSH_AUTH_SOCK": str(root / "sockets" / "agent.sock"),
            "REMOTE_CONTAINERS_IPC": str(root / "sockets" / "remote.sock"),
            "VSCODE_GIT_IPC_HANDLE": str(root / "sockets" / "git.sock"),
        }
        path = str(root / offender)
        with pytest.raises(ValueError, match="overlaps") as raised:
            _policy(tmp_path, LINUX, env=_environment(tmp_path, **{variable: values[variable]}), allow_write=[path])
        assert path in str(raised.value)

    @pytest.mark.unit
    def test_the_policy_refuses_an_allowed_path_that_holds_the_operator_rules_file(self, tmp_path: Path) -> None:
        layout = _paths(tmp_path)
        with pytest.raises(ValueError, match="overlaps"):
            _policy(tmp_path, LINUX, allow_write=[str(layout["workspace"] / "backlog" / "config")])

    @pytest.mark.unit
    def test_the_parent_of_a_protected_path_is_refused_too(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="overlaps"):
            _policy(tmp_path, LINUX, allow_write=[str(_paths(tmp_path)["home"])])


class TestTheOverlapRule:
    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("first", "second", "expected"),
        [
            ("/a/b", "/a/b", True),
            ("/a/b", "/a/b/c", True),
            ("/a/b/c", "/a/b", True),
            ("/a/b", "/a/bc", False),
            ("/a/b", "/a/c", False),
            ("/a/b/../b", "/a/b", True),
        ],
    )
    def test_equal_parent_and_child_overlap_and_a_shared_prefix_does_not(
        self, first: str, second: str, expected: bool
    ) -> None:
        assert agent_sandbox.overlaps(Path(first), Path(second)) is expected

    @pytest.mark.unit
    def test_on_darwin_the_comparison_ignores_case_and_on_linux_it_does_not(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        shouted = home / ".SSH"
        assert agent_sandbox.refused_overlap(shouted, home, {}, system=DARWIN) == home / ".ssh"
        assert agent_sandbox.refused_overlap(shouted, home, {}, system=LINUX) is None
        assert agent_sandbox.overlaps(shouted, home / ".ssh", ignore_case=True) is True
        assert agent_sandbox.overlaps(shouted / "key", home / ".ssh", ignore_case=True) is True
        assert agent_sandbox.overlaps(shouted, home / ".ssh") is False
        assert agent_sandbox.overlaps(shouted, home / ".ssh", ignore_case=False) is False

    @pytest.mark.unit
    @pytest.mark.parametrize(("system", "refused"), [(DARWIN, True), (LINUX, False)])
    def test_the_comparison_follows_the_system_the_code_runs_on_unless_one_is_given(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system: str, refused: bool
    ) -> None:
        home = tmp_path.resolve() / "home"
        monkeypatch.setattr(agent_sandbox.platform, "system", lambda: system)
        assert (agent_sandbox.refused_overlap(home / ".SSH", home, {}) is not None) is refused

    @pytest.mark.unit
    def test_a_link_into_a_protected_path_overlaps_it(self, tmp_path: Path) -> None:
        protected = tmp_path.resolve() / "protected"
        protected.mkdir()
        link = tmp_path.resolve() / "innocent"
        link.symlink_to(protected)
        assert agent_sandbox.overlaps(link / "inside", protected) is True

    @pytest.mark.unit
    def test_the_refusal_names_the_first_protected_path_overlapped(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        found = agent_sandbox.refused_overlap(home / ".ssh" / "keys", home, {})
        assert found == home / ".ssh"

    @pytest.mark.unit
    def test_an_unrelated_path_is_not_refused(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        assert agent_sandbox.refused_overlap(Path("/opt/data"), home, {}) is None

    @pytest.mark.unit
    def test_the_state_directory_is_the_broker_directory_under_the_state_home(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        assert agent_sandbox.state_directory(home, {}) == home / ".local" / "state" / "devbench"
        state = tmp_path.resolve() / "state"
        assert agent_sandbox.state_directory(home, {"XDG_STATE_HOME": str(state)}) == state / "devbench"

    @pytest.mark.unit
    def test_an_empty_state_home_means_the_default_and_a_relative_one_is_an_error(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        assert agent_sandbox.state_directory(home, {"XDG_STATE_HOME": ""}) == home / ".local" / "state" / "devbench"
        with pytest.raises(ValueError, match="XDG_STATE_HOME"):
            agent_sandbox.state_directory(home, {"XDG_STATE_HOME": "relative/state"})

    @pytest.mark.unit
    @pytest.mark.parametrize("state_set", [False, True])
    def test_everything_under_the_state_directory_is_protected(self, tmp_path: Path, state_set: bool) -> None:
        home = tmp_path.resolve() / "home"
        env = {"XDG_STATE_HOME": str(tmp_path.resolve() / "state")} if state_set else {}
        inside = agent_sandbox.state_directory(home, env) / "push-staging" / "x" / "repo.git"
        assert agent_sandbox.refused_overlap(inside, home, env) == agent_sandbox.state_directory(home, env)

    @pytest.mark.unit
    def test_the_git_config_the_ssh_directory_and_the_token_file_are_protected(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        token = tmp_path.resolve() / "tokens" / "gh"
        assert agent_sandbox.refused_overlap(home / ".gitconfig", home, {}) == home / ".gitconfig"
        config = home / ".config" / "git" / "config"
        assert agent_sandbox.refused_overlap(config, home, {}) == config
        assert agent_sandbox.refused_overlap(home / ".ssh", home, {}) == home / ".ssh"
        assert agent_sandbox.refused_overlap(token, home, {"DEVBENCH_GH_TOKEN_FILE": str(token)}) == token
        assert agent_sandbox.refused_overlap(home / ".gh_token_env", home, {}) == home / ".gh_token_env"

    @pytest.mark.unit
    def test_the_token_file_comes_from_the_environment_mapping_given_and_not_the_process_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path.resolve() / "home"
        elsewhere = tmp_path.resolve() / "elsewhere" / "token"
        monkeypatch.setenv("DEVBENCH_GH_TOKEN_FILE", str(elsewhere))
        assert agent_sandbox.refused_overlap(elsewhere, home, {}) is None


class TestThePolicyHash:
    @pytest.mark.unit
    def test_the_hash_is_a_stable_hex_prefix_of_the_sorted_compact_json(self, tmp_path: Path) -> None:
        import hashlib

        policy = _policy(tmp_path, LINUX)
        digest = hashlib.sha256(json.dumps(policy, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        result = agent_sandbox.policy_hash(policy)
        assert result == digest[:AGENT_SANDBOX_POLICY_HASH_LENGTH]
        assert re.fullmatch(rf"[0-9a-f]{{{AGENT_SANDBOX_POLICY_HASH_LENGTH}}}", result)
        assert agent_sandbox.policy_hash(_policy(tmp_path, LINUX)) == result

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "change",
        [
            {"allow_write": []},
            {"checkouts": []},
            {"denied_env_names": ["GH_TOKEN"]},
            {"broker_socket": None},
        ],
    )
    def test_the_hash_changes_when_a_list_changes(self, tmp_path: Path, change: dict[str, Any]) -> None:
        assert agent_sandbox.policy_hash(_policy(tmp_path, DARWIN, **change)) != agent_sandbox.policy_hash(
            _policy(tmp_path, DARWIN)
        )

    @pytest.mark.unit
    def test_the_hash_does_not_depend_on_key_order(self) -> None:
        assert agent_sandbox.policy_hash({"a": 1, "b": [1, 2]}) == agent_sandbox.policy_hash({"b": [1, 2], "a": 1})


class TestThePerRunDirectory:
    @pytest.mark.unit
    def test_it_is_a_private_directory_holding_an_empty_docker_config_and_is_removed_afterwards(self) -> None:
        with agent_sandbox.run_directory() as root:
            assert root.is_dir()
            assert stat.S_IMODE(root.stat().st_mode) == 0o700
            docker_config = root / AGENT_DOCKER_CONFIG_DIR_NAME
            assert docker_config.is_dir()
            assert stat.S_IMODE(docker_config.stat().st_mode) == 0o700
            assert list(docker_config.iterdir()) == []
            assert root.name.startswith("devbench-run-")
            seen = root
        assert not seen.exists()

    @pytest.mark.unit
    def test_it_is_removed_when_the_body_raises(self) -> None:
        with pytest.raises(RuntimeError, match="boom"), agent_sandbox.run_directory() as root:
            (root / "scratch").mkdir()
            seen = root
            raise RuntimeError("boom")
        assert not seen.exists()

    @pytest.mark.unit
    def test_two_runs_never_share_a_directory(self) -> None:
        with agent_sandbox.run_directory() as first, agent_sandbox.run_directory() as second:
            assert first != second

    @pytest.mark.unit
    def test_a_subdirectory_made_unreadable_during_the_run_is_removed_too(self, tmp_path: Path) -> None:
        """A command that ran with the run directory writable may leave a directory nobody can list. If the tests ever
        run as a user that ignores modes, the directory is removable anyway and the test still passes."""
        outside_file = tmp_path / "outside-file"
        outside_file.write_text("x", encoding="utf-8")
        outside_file.chmod(0o644)
        outside_directory = tmp_path / "outside-directory"
        outside_directory.mkdir()
        outside_directory.chmod(0o755)
        with agent_sandbox.run_directory() as root:
            locked = root / "locked"
            (locked / "inner").mkdir(parents=True)
            (locked / "inner" / "file").write_text("x", encoding="utf-8")
            (locked / "inner").chmod(0o000)
            locked.chmod(0o000)
            (root / "link-to-a-file").symlink_to(outside_file)
            (root / "link-to-a-directory").symlink_to(outside_directory)
            seen = root
        assert not seen.exists()
        assert stat.S_IMODE(outside_file.stat().st_mode) == 0o644
        assert stat.S_IMODE(outside_directory.stat().st_mode) == 0o755

    @pytest.mark.unit
    def test_a_directory_that_cannot_be_removed_is_logged_once_and_never_raised(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        import shutil

        from devbench.constants import AGENT_RUN_DIR_REMOVE_FAILED_LOG_FORMAT

        def _refuse(path: object, *args: object, **kwargs: object) -> None:
            raise OSError("device or resource busy")

        with pytest.MonkeyPatch.context() as patch, caplog.at_level(logging.DEBUG, logger=agent_sandbox.__name__):
            patch.setattr(agent_sandbox.shutil, "rmtree", _refuse)
            with agent_sandbox.run_directory() as root:
                seen = root
        records = [record for record in caplog.records if record.name == agent_sandbox.__name__]
        assert [record.levelno for record in records] == [logging.ERROR]
        assert records[0].getMessage() == AGENT_RUN_DIR_REMOVE_FAILED_LOG_FORMAT % (seen, "device or resource busy")
        assert seen.is_dir()
        shutil.rmtree(seen)

    @pytest.mark.unit
    def test_a_restore_of_owner_access_that_fails_does_not_stop_the_removal(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def _fail(root: object) -> None:
            raise OSError("restore failed")

        monkeypatch.setattr(agent_sandbox, "_restore_owner_access", _fail)
        with caplog.at_level(logging.DEBUG, logger=agent_sandbox.__name__), agent_sandbox.run_directory() as root:
            seen = root
        assert not seen.exists()
        assert [record for record in caplog.records if record.name == agent_sandbox.__name__] == []

    @pytest.mark.unit
    def test_a_failed_restore_and_a_failed_removal_log_the_reason_of_the_removal_once(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        import shutil

        from devbench.constants import AGENT_RUN_DIR_REMOVE_FAILED_LOG_FORMAT

        def _fail_restore(root: object) -> None:
            raise OSError("restore failed")

        def _refuse(path: object, *args: object, **kwargs: object) -> None:
            raise OSError("device or resource busy")

        with monkeypatch.context() as patch, caplog.at_level(logging.DEBUG, logger=agent_sandbox.__name__):
            patch.setattr(agent_sandbox, "_restore_owner_access", _fail_restore)
            patch.setattr(agent_sandbox.shutil, "rmtree", _refuse)
            with agent_sandbox.run_directory() as root:
                seen = root
        records = [record for record in caplog.records if record.name == agent_sandbox.__name__]
        assert [record.levelno for record in records] == [logging.ERROR]
        assert records[0].getMessage() == AGENT_RUN_DIR_REMOVE_FAILED_LOG_FORMAT % (seen, "device or resource busy")
        assert "restore failed" not in records[0].getMessage()
        assert seen.is_dir()
        shutil.rmtree(seen)


def _shims(tmp_path: Path, *, bwrap: str | None, socat: bool) -> str:
    """A folder of shims: ``bwrap`` runs *bwrap* as its body, ``socat`` exits 0. Returns the folder as a PATH."""
    folder = tmp_path / "shims"
    folder.mkdir()
    if bwrap is not None:
        script = folder / "bwrap"
        script.write_text(f"#!/bin/sh\n{bwrap}\n", encoding="utf-8")
        script.chmod(0o755)
    if socat:
        script = folder / "socat"
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
    return str(folder)


class TestThePreflight:
    @pytest.mark.unit
    def test_both_tools_missing_gives_one_message_each_naming_the_tool_and_its_install_commands(
        self, tmp_path: Path
    ) -> None:
        errors = agent_sandbox.preflight_errors(LINUX, _shims(tmp_path, bwrap=None, socat=False))
        assert errors == [
            "agent sessions need bwrap on Linux and it is not on PATH. Install it with: "
            "sudo apt-get install -y bubblewrap (Debian, Ubuntu), sudo dnf install -y bubblewrap (Fedora) "
            "or sudo pacman -S bubblewrap (Arch).",
            "agent sessions need socat on Linux and it is not on PATH. Install it with: "
            "sudo apt-get install -y socat (Debian, Ubuntu), sudo dnf install -y socat (Fedora) "
            "or sudo pacman -S socat (Arch).",
        ]

    @pytest.mark.unit
    def test_a_missing_socat_alone_is_reported_and_the_trial_still_runs(self, tmp_path: Path) -> None:
        errors = agent_sandbox.preflight_errors(LINUX, _shims(tmp_path, bwrap="exit 0", socat=False))
        assert len(errors) == 1
        assert errors[0].startswith("agent sessions need socat on Linux")

    @pytest.mark.unit
    def test_a_missing_bwrap_alone_is_reported_and_no_trial_runs(self, tmp_path: Path) -> None:
        errors = agent_sandbox.preflight_errors(LINUX, _shims(tmp_path, bwrap=None, socat=True))
        assert len(errors) == 1
        assert errors[0].startswith("agent sessions need bwrap on Linux")

    @pytest.mark.unit
    def test_macos_needs_neither_tool_and_runs_no_process(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _no_process(*args: object, **kwargs: object) -> None:
            raise AssertionError("no process may run on macOS")

        monkeypatch.setattr(subprocess, "run", _no_process)
        assert agent_sandbox.preflight_errors(DARWIN, _shims(tmp_path, bwrap=None, socat=False)) == []

    @pytest.mark.unit
    def test_a_failing_trial_names_the_first_line_of_the_bwrap_error_and_the_doc_anchor(self, tmp_path: Path) -> None:
        body = f"echo '{_FAKE_BWRAP_ERROR}' >&2\necho 'second line' >&2\nexit 1"
        errors = agent_sandbox.preflight_errors(LINUX, _shims(tmp_path, bwrap=body, socat=True))
        assert errors == [
            f"the agent sandbox cannot start on this machine: {_FAKE_BWRAP_ERROR}. On Ubuntu 24.04 and later "
            "AppArmor restricts unprivileged user namespaces, and a container needs the setting of its host; "
            "see docs/zero-to-ready.md#agent-sandbox-on-linux."
        ]

    @pytest.mark.unit
    def test_a_failing_trial_with_no_output_still_fails_with_the_exit_code(self, tmp_path: Path) -> None:
        errors = agent_sandbox.preflight_errors(LINUX, _shims(tmp_path, bwrap="exit 3", socat=True))
        assert len(errors) == 1
        assert "exited with code 3" in errors[0]

    @pytest.mark.unit
    def test_a_bwrap_that_cannot_be_executed_is_reported_with_the_reason(self, tmp_path: Path) -> None:
        folder = tmp_path / "shims"
        folder.mkdir()
        broken = folder / "bwrap"
        broken.write_bytes(b"\x00\x01 not an executable format\n")
        broken.chmod(0o755)
        (folder / "socat").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (folder / "socat").chmod(0o755)
        errors = agent_sandbox.preflight_errors(LINUX, str(folder))
        assert len(errors) == 1
        assert errors[0].startswith("the agent sandbox cannot start on this machine: ")
        assert "docs/zero-to-ready.md#agent-sandbox-on-linux" in errors[0]

    @pytest.mark.unit
    def test_a_trial_that_times_out_says_so_without_waiting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _times_out(argv: list[str], **kwargs: Any) -> None:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

        monkeypatch.setattr(subprocess, "run", _times_out)
        errors = agent_sandbox.preflight_errors(LINUX, _shims(tmp_path, bwrap="exit 0", socat=True))
        assert errors == [
            "the agent sandbox cannot start on this machine: the trial run of bwrap did not finish within "
            f"{AGENT_SANDBOX_PROBE_TIMEOUT_SECONDS} seconds; see docs/zero-to-ready.md#agent-sandbox-on-linux."
        ]

    @pytest.mark.unit
    def test_a_passing_trial_gives_no_message(self, tmp_path: Path) -> None:
        assert agent_sandbox.preflight_errors(LINUX, _shims(tmp_path, bwrap="exit 0", socat=True)) == []

    @pytest.mark.unit
    def test_the_trial_is_the_exact_command_with_a_timeout_and_never_a_shell(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        recorded: dict[str, Any] = {}

        def _record(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            recorded["argv"] = argv
            recorded["kwargs"] = kwargs
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(subprocess, "run", _record)
        folder = _shims(tmp_path, bwrap="exit 0", socat=True)
        assert agent_sandbox.preflight_errors(LINUX, folder) == []
        assert recorded["argv"] == [str(Path(folder) / "bwrap"), *AGENT_SANDBOX_TRIAL_ARGS]
        assert "--unshare-net" in recorded["argv"]
        assert recorded["kwargs"]["timeout"] == AGENT_SANDBOX_PROBE_TIMEOUT_SECONDS
        assert recorded["kwargs"].get("shell", False) is False


# ---------------------------------------------------------------------------
# The mask roots, the product policy, the per-run tmp directory and the hidden Docker locations
# ---------------------------------------------------------------------------


def _mask_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Point the two fixed directories of the masks at folders under *tmp_path* so no test reads the real ones."""
    fixed = tmp_path.resolve() / "fixed-temp"
    run_user = tmp_path.resolve() / "run-user"
    fixed.mkdir()
    run_user.mkdir()
    monkeypatch.setattr(agent_sandbox, "SANDBOX_MASK_TEMP_DIR", str(fixed))
    monkeypatch.setattr(agent_sandbox, "SANDBOX_RUN_USER_DIR", str(run_user))
    return {"fixed": fixed, "run_user": run_user, "euid_dir": run_user / "1234"}


class TestTheMaskRoots:
    @pytest.mark.unit
    def test_the_fixed_temp_directory_is_listed_once_when_it_is_the_temp_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = _mask_layout(tmp_path, monkeypatch)
        assert agent_sandbox.mask_roots({"TMPDIR": str(layout["fixed"])}, 1234, system=LINUX) == [layout["fixed"]]

    @pytest.mark.unit
    def test_the_temp_directory_follows_when_it_differs_and_is_read_from_the_mapping_given(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = _mask_layout(tmp_path, monkeypatch)
        other = tmp_path.resolve() / "other-temp"
        other.mkdir()
        roots = agent_sandbox.mask_roots({"TMPDIR": str(other)}, 1234, system=LINUX)
        assert roots == [layout["fixed"], other]

    @pytest.mark.unit
    @pytest.mark.parametrize("configured", ["", "relative/temp"])
    def test_an_empty_or_relative_temp_variable_means_the_temp_directory_of_the_process(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: str
    ) -> None:
        layout = _mask_layout(tmp_path, monkeypatch)
        process_temp = tmp_path.resolve() / "process-temp"
        process_temp.mkdir()
        monkeypatch.setattr(agent_sandbox.tempfile, "gettempdir", lambda: str(process_temp))
        roots = agent_sandbox.mask_roots({"TMPDIR": configured}, 1234, system=LINUX)
        assert roots == [layout["fixed"], process_temp]

    @pytest.mark.unit
    def test_the_run_user_directory_comes_from_the_user_id_and_not_from_the_runtime_variable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = _mask_layout(tmp_path, monkeypatch)
        layout["euid_dir"].mkdir()
        roots = agent_sandbox.mask_roots({"TMPDIR": str(layout["fixed"])}, 1234, system=LINUX)
        assert roots == [layout["fixed"], layout["euid_dir"]]

    @pytest.mark.unit
    def test_a_runtime_variable_that_names_the_run_user_directory_lists_it_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = _mask_layout(tmp_path, monkeypatch)
        layout["euid_dir"].mkdir()
        environ = {"TMPDIR": str(layout["fixed"]), "XDG_RUNTIME_DIR": str(layout["euid_dir"])}
        assert agent_sandbox.mask_roots(environ, 1234, system=LINUX) == [layout["fixed"], layout["euid_dir"]]

    @pytest.mark.unit
    def test_a_root_that_does_not_exist_is_left_out_and_never_made(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = _mask_layout(tmp_path, monkeypatch)
        roots = agent_sandbox.mask_roots({"TMPDIR": str(layout["fixed"])}, 1234, system=LINUX)
        assert layout["euid_dir"] not in roots
        assert not layout["euid_dir"].exists()

    @pytest.mark.unit
    @pytest.mark.parametrize("system", [DARWIN, "Windows", ""])
    def test_only_linux_has_mask_roots(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system: str) -> None:
        layout = _mask_layout(tmp_path, monkeypatch)
        layout["euid_dir"].mkdir()
        assert agent_sandbox.mask_roots({"TMPDIR": str(layout["fixed"])}, 1234, system=system) == []

    @pytest.mark.unit
    def test_the_system_is_the_one_the_code_runs_on_unless_one_is_given(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        layout = _mask_layout(tmp_path, monkeypatch)
        monkeypatch.setattr(agent_sandbox.platform, "system", lambda: DARWIN)
        assert agent_sandbox.mask_roots({"TMPDIR": str(layout["fixed"])}, 1234) == []
        monkeypatch.setattr(agent_sandbox.platform, "system", lambda: LINUX)
        assert agent_sandbox.mask_roots({"TMPDIR": str(layout["fixed"])}, 1234) == [layout["fixed"]]


def _product_policy(tmp_path: Path, system: str, **overrides: Any) -> dict[str, Any]:
    """The policy as `start` builds it on Linux: the four optional inputs given."""
    layout = _paths(tmp_path)
    run_root = tmp_path.resolve() / "devbench-run-abc"
    inputs: dict[str, Any] = {
        "run_root": run_root,
        "mask_roots": [tmp_path.resolve() / "masked", tmp_path.resolve() / "also-masked"],
        "docker_socket": layout["run_dir"] / "docker.sock",
        "extra_deny_read": [],
    }
    inputs.update(overrides)
    return _policy(tmp_path, system, **inputs)


class TestTheProductPolicy:
    @pytest.mark.unit
    @pytest.mark.parametrize("system", PLATFORMS)
    def test_the_four_inputs_left_at_their_defaults_give_the_policy_of_the_sandbox_unit_exactly(
        self, tmp_path: Path, system: str
    ) -> None:
        explicit = _policy(tmp_path, system, run_root=None, mask_roots=(), docker_socket=None, extra_deny_read=())
        assert explicit == _policy(tmp_path, system) == _expected(tmp_path, system)
        assert agent_sandbox.policy_hash(explicit) == agent_sandbox.policy_hash(_expected(tmp_path, system))

    @pytest.mark.unit
    def test_the_linux_product_policy_differs_in_exactly_the_three_lists(self, tmp_path: Path) -> None:
        base = _policy(tmp_path, LINUX)
        product = _product_policy(tmp_path, LINUX)
        run_root = tmp_path.resolve() / "devbench-run-abc"
        masks = [str(tmp_path.resolve() / "masked"), str(tmp_path.resolve() / "also-masked")]
        base_sandbox, product_sandbox = base["sandbox"], product["sandbox"]
        temp = str(tmp_path.resolve() / "tmp")
        swapped = [
            *base_sandbox["filesystem"]["allowWrite"][:2],
            str(run_root / "tmp"),
            str(run_root / "docker-config"),
            *base_sandbox["filesystem"]["allowWrite"][3:],
        ]
        assert base_sandbox["filesystem"]["allowWrite"][2] == temp
        assert product_sandbox["filesystem"]["allowWrite"] == swapped
        assert product_sandbox["filesystem"]["denyRead"] == [*base_sandbox["filesystem"]["denyRead"], *masks]
        assert product_sandbox["network"]["deniedDomains"] == [
            *base_sandbox["network"]["deniedDomains"],
            "localhost",
            "127.0.0.1",
        ]
        product_sandbox["filesystem"]["allowWrite"] = base_sandbox["filesystem"]["allowWrite"]
        product_sandbox["filesystem"]["denyRead"] = base_sandbox["filesystem"]["denyRead"]
        product_sandbox["network"]["deniedDomains"] = base_sandbox["network"]["deniedDomains"]
        assert product == base

    @pytest.mark.unit
    def test_no_permission_rule_names_a_mask_root_or_anything_inside_one(self, tmp_path: Path) -> None:
        rules = _product_policy(tmp_path, LINUX)["permissions"]["deny"]
        for root in ("masked", "also-masked"):
            assert not [rule for rule in rules if str(tmp_path.resolve() / root) in rule]

    @pytest.mark.unit
    def test_a_mask_root_that_is_already_in_the_hidden_list_keeps_its_rules_and_is_listed_once(
        self, tmp_path: Path
    ) -> None:
        runtime_dir = _paths(tmp_path)["runtime_dir"]
        policy = _product_policy(tmp_path, LINUX, mask_roots=[runtime_dir, tmp_path.resolve() / "masked"])
        deny_read = policy["sandbox"]["filesystem"]["denyRead"]
        assert deny_read.count(str(runtime_dir)) == 1
        assert deny_read[-1] == str(tmp_path.resolve() / "masked")
        assert f"Read(/{runtime_dir})" in policy["permissions"]["deny"]

    @pytest.mark.unit
    def test_the_product_policy_never_allows_a_read_a_domain_or_a_new_key(self, tmp_path: Path) -> None:
        policy = _product_policy(tmp_path, LINUX)
        assert "allowRead" not in _walk_keys(policy)
        assert "allowedDomains" not in _walk_keys(policy)
        assert _walk_keys(policy) == _walk_keys(_policy(tmp_path, LINUX))

    @pytest.mark.unit
    def test_on_macos_the_run_root_changes_nothing(self, tmp_path: Path) -> None:
        darwin = _product_policy(tmp_path, DARWIN, docker_socket=None, mask_roots=())
        assert darwin == _policy(tmp_path, DARWIN)

    @pytest.mark.unit
    def test_the_temp_directory_is_not_listed_when_the_run_root_is_given(self, tmp_path: Path) -> None:
        allow_write = _product_policy(tmp_path, LINUX)["sandbox"]["filesystem"]["allowWrite"]
        assert str(tmp_path.resolve() / "tmp") not in allow_write

    @pytest.mark.unit
    def test_extra_deny_read_is_a_hidden_location_in_every_sense(self, tmp_path: Path) -> None:
        extra = tmp_path.resolve() / "hidden-daemon" / "docker.sock"
        policy = _policy(tmp_path, LINUX, extra_deny_read=[extra])
        deny_read = policy["sandbox"]["filesystem"]["denyRead"]
        base_read = _policy(tmp_path, LINUX)["sandbox"]["filesystem"]["denyRead"]
        assert deny_read == [*base_read, str(extra)]
        assert f"Read(/{extra})" in policy["permissions"]["deny"]
        assert f"Edit(/{extra}/**)" in policy["permissions"]["deny"]

    @pytest.mark.unit
    def test_a_writable_path_over_an_extra_hidden_location_is_refused_with_the_message_of_the_sandbox_unit(
        self, tmp_path: Path
    ) -> None:
        extra = tmp_path.resolve() / "hidden-daemon"
        entry = str(extra / "inside")
        with pytest.raises(ValueError, match=re.escape(f"agent_sandbox.allow_write path '{entry}' overlaps")):
            _policy(tmp_path, LINUX, extra_deny_read=[extra], allow_write=[entry])

    @pytest.mark.unit
    @pytest.mark.parametrize("system", PLATFORMS)
    def test_a_relative_extra_hidden_location_is_refused(self, tmp_path: Path, system: str) -> None:
        with pytest.raises(ValueError, match="absolute path"):
            _policy(tmp_path, system, extra_deny_read=[Path("relative")])

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("broker", "docker", "expected"),
        [
            (True, True, ["broker.sock", "chosen/docker.sock"]),
            (True, False, ["broker.sock", "docker.sock"]),
            (False, True, ["chosen/docker.sock"]),
            (False, False, []),
        ],
        ids=["both", "broker-only", "docker-only", "neither"],
    )
    def test_the_macos_socket_list_is_the_builder_inputs(
        self, tmp_path: Path, broker: bool, docker: bool, expected: list[str]
    ) -> None:
        run_dir = _paths(tmp_path)["run_dir"]
        chosen = tmp_path.resolve() / "chosen" / "docker.sock"
        policy = _policy(
            tmp_path,
            DARWIN,
            broker_socket=run_dir / "broker.sock" if broker else None,
            docker_socket=chosen if docker else None,
        )
        names = [str(run_dir / "broker.sock"), str(run_dir / "docker.sock"), str(chosen)]
        mapping = {"broker.sock": names[0], "docker.sock": names[1], "chosen/docker.sock": names[2]}
        assert policy["sandbox"]["network"]["allowUnixSockets"] == [mapping[name] for name in expected]

    @pytest.mark.unit
    def test_linux_ignores_the_docker_socket_and_allows_every_socket(self, tmp_path: Path) -> None:
        network = _policy(tmp_path, LINUX, docker_socket=tmp_path / "docker.sock")["sandbox"]["network"]
        assert network["allowAllUnixSockets"] is True
        assert "allowUnixSockets" not in network

    @pytest.mark.unit
    @pytest.mark.parametrize("entry", ["roots/masked", "roots/masked/../../roots"], ids=["equal", "parent"])
    def test_a_writable_entry_that_equals_or_contains_a_mask_root_is_refused_with_key_and_value(
        self, tmp_path: Path, entry: str
    ) -> None:
        masked = tmp_path.resolve() / "roots" / "masked"
        value = str(tmp_path.resolve() / entry)
        message = f"agent_sandbox.allow_write path '{value}' equals or contains '{masked}'"
        with pytest.raises(ValueError, match=re.escape(message)):
            _product_policy(tmp_path, LINUX, mask_roots=[masked], allow_write=[value])

    @pytest.mark.unit
    def test_a_link_to_a_mask_root_is_refused(self, tmp_path: Path) -> None:
        masked = tmp_path.resolve() / "roots" / "masked"
        masked.mkdir(parents=True)
        link = tmp_path.resolve() / "link-to-masked"
        link.symlink_to(masked)
        message = f"agent_sandbox.allow_write path '{link}' equals or contains '{masked}'"
        with pytest.raises(ValueError, match=re.escape(message)):
            _product_policy(tmp_path, LINUX, mask_roots=[masked], allow_write=[str(link)])

    @pytest.mark.unit
    def test_a_writable_entry_strictly_inside_a_mask_root_stays_allowed(self, tmp_path: Path) -> None:
        masked = tmp_path.resolve() / "roots" / "masked"
        inside = str(masked / "chosen")
        policy = _product_policy(tmp_path, LINUX, mask_roots=[masked], allow_write=[inside])
        assert inside in policy["sandbox"]["filesystem"]["allowWrite"]

    @pytest.mark.unit
    def test_without_mask_roots_the_same_entry_is_not_a_mask_refusal(self, tmp_path: Path) -> None:
        entry = str(tmp_path.resolve() / "roots" / "masked")
        assert entry in _policy(tmp_path, LINUX, allow_write=[entry])["sandbox"]["filesystem"]["allowWrite"]

    @pytest.mark.unit
    def test_the_builder_does_not_refuse_a_state_directory_inside_a_mask_root(self, tmp_path: Path) -> None:
        # The refusal belongs to the start command, which has the state directory in hand; the builder only lists.
        masked = tmp_path.resolve() / "masked"
        env = _environment(tmp_path, XDG_STATE_HOME=str(masked / "state"))

        policy = _product_policy(tmp_path, LINUX, env=env, mask_roots=[masked])

        assert str(masked) in policy["sandbox"]["filesystem"]["denyRead"]


class TestTheCoveredRoot:
    @pytest.mark.unit
    def test_a_path_that_equals_or_contains_a_root_is_covered_by_the_first_such_root(self, tmp_path: Path) -> None:
        root = tmp_path.resolve() / "a" / "root"
        other = tmp_path.resolve() / "b"
        root.mkdir(parents=True)
        other.mkdir()
        assert agent_sandbox.covered_root(root, [other, root]) == root
        assert agent_sandbox.covered_root(root.parent, [other, root]) == root
        assert agent_sandbox.covered_root(tmp_path.resolve(), [root, other]) == root

    @pytest.mark.unit
    def test_the_filesystem_root_and_a_system_parent_cover_the_roots_they_hold(self) -> None:
        roots = [Path("/run/user/1234")]
        assert agent_sandbox.covered_root(Path("/"), roots) == roots[0]
        assert agent_sandbox.covered_root(Path("/run"), roots) == roots[0]
        assert agent_sandbox.covered_root(Path("/run/user"), roots) == roots[0]

    @pytest.mark.unit
    def test_a_path_strictly_inside_a_root_or_unrelated_to_it_is_not_covered(self, tmp_path: Path) -> None:
        root = tmp_path.resolve() / "root"
        (root / "inside").mkdir(parents=True)
        assert agent_sandbox.covered_root(root / "inside", [root]) is None
        assert agent_sandbox.covered_root(tmp_path.resolve() / "rootless", [root]) is None
        assert agent_sandbox.covered_root(root, []) is None

    @pytest.mark.unit
    def test_a_link_to_a_root_is_covered(self, tmp_path: Path) -> None:
        root = tmp_path.resolve() / "root"
        root.mkdir()
        link = tmp_path.resolve() / "link"
        link.symlink_to(root)
        assert agent_sandbox.covered_root(link, [root]) == root

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("state", "root", "expected"),
        [
            ("state", "state", "root"),
            ("state/devbench", "state", "root"),
            ("state", "state/devbench", None),
            ("elsewhere/devbench", "state", None),
        ],
        ids=["equal", "inside", "above", "outside"],
    )
    def test_the_state_directory_is_refused_only_when_it_is_the_root_or_inside_it(
        self, tmp_path: Path, state: str, root: str, expected: str | None
    ) -> None:
        masked = tmp_path.resolve() / root
        masked.mkdir(parents=True, exist_ok=True)
        found = agent_sandbox.state_directory_mask_root(tmp_path.resolve() / state, [masked])
        assert found == (masked if expected else None)

    @pytest.mark.unit
    def test_a_state_directory_reached_through_a_link_is_refused(self, tmp_path: Path) -> None:
        masked = tmp_path.resolve() / "masked"
        masked.mkdir()
        link = tmp_path.resolve() / "link"
        link.symlink_to(masked)
        assert agent_sandbox.state_directory_mask_root(link / "devbench", [masked]) == masked


class TestTheExtraProtectedSet:
    @pytest.mark.unit
    def test_an_extra_protected_location_is_refused_and_named(self, tmp_path: Path) -> None:
        layout = _paths(tmp_path)
        extra = tmp_path.resolve() / "daemon" / "docker.sock"
        found = agent_sandbox.refused_overlap(
            extra, layout["home"], _environment(tmp_path), system=LINUX, extra=[extra.parent]
        )
        assert found == extra.parent

    @pytest.mark.unit
    def test_without_an_extra_set_the_refusal_is_the_one_of_the_sandbox_unit(self, tmp_path: Path) -> None:
        layout = _paths(tmp_path)
        extra = tmp_path.resolve() / "daemon"
        env = _environment(tmp_path)
        assert agent_sandbox.refused_overlap(extra, layout["home"], env, system=LINUX) is None
        assert agent_sandbox.refused_overlap(extra, layout["home"], env, system=LINUX, extra=()) is None
        refused = agent_sandbox.refused_overlap(layout["home"] / ".ssh", layout["home"], env, system=LINUX)
        assert refused is not None
        assert refused.name == ".ssh"

    @pytest.mark.unit
    def test_the_extra_set_comes_after_the_protected_paths_of_the_sandbox_unit(self, tmp_path: Path) -> None:
        layout = _paths(tmp_path)
        env = _environment(tmp_path)
        both = layout["home"] / ".ssh"
        found = agent_sandbox.refused_overlap(both, layout["home"], env, system=LINUX, extra=[both.parent])
        assert found == both


class TestTheDockerHiddenPaths:
    @pytest.mark.unit
    def test_docker_desktop_is_listed_against_the_home_directory_and_nothing_else_without_a_socket(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path.resolve() / "home"
        assert agent_sandbox.docker_hidden_paths(home, None) == [home / ".docker" / "desktop"]

    @pytest.mark.unit
    def test_a_configured_socket_is_listed_after_it(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        socket_path = tmp_path.resolve() / "dind" / "docker.sock"
        assert agent_sandbox.docker_hidden_paths(home, str(socket_path)) == [home / ".docker" / "desktop", socket_path]

    @pytest.mark.unit
    def test_a_socket_that_is_already_listed_is_not_listed_twice(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        desktop = home / ".docker" / "desktop"
        assert agent_sandbox.docker_hidden_paths(home, str(desktop)) == [desktop]

    @pytest.mark.unit
    def test_it_holds_no_location_the_hidden_list_of_the_sandbox_unit_already_holds(self, tmp_path: Path) -> None:
        layout = _paths(tmp_path)
        hidden = agent_sandbox.hidden_read_paths(layout["home"], _environment(tmp_path))
        extra = agent_sandbox.docker_hidden_paths(layout["home"], None)
        assert not [path for path in extra if agent_sandbox._lies_in(path, hidden)]


class TestThePerRunTmpDirectory:
    @pytest.mark.unit
    def test_it_is_a_private_directory_inside_the_run_directory_and_the_call_is_repeatable(self) -> None:
        with agent_sandbox.run_directory() as root:
            first = agent_sandbox.ensure_tmp_directory(root)
            assert first == root / "tmp"
            assert first.is_dir()
            assert stat.S_IMODE(first.stat().st_mode) == 0o700
            (first / "kept").write_text("x", encoding="utf-8")
            assert agent_sandbox.ensure_tmp_directory(root) == first
            assert (first / "kept").read_text(encoding="utf-8") == "x"

    @pytest.mark.unit
    @pytest.mark.parametrize("raises", [False, True], ids=["normal-exit", "exception"])
    def test_the_removal_of_the_run_directory_takes_it_along(self, raises: bool) -> None:
        seen: list[Path] = []
        try:
            with agent_sandbox.run_directory() as root:
                seen.append(agent_sandbox.ensure_tmp_directory(root))
                if raises:
                    raise RuntimeError("boom")
        except RuntimeError:
            assert raises
        assert seen
        assert not seen[0].exists()
        assert not seen[0].parent.exists()

    @pytest.mark.unit
    def test_the_run_id_is_the_directory_name_without_the_prefix(self, tmp_path: Path) -> None:
        assert agent_sandbox.run_id(tmp_path / "devbench-run-a1b2c3") == "a1b2c3"
        assert agent_sandbox.run_id(tmp_path / "other-name") == "other-name"

    @pytest.mark.unit
    def test_the_run_id_of_a_real_run_directory_names_no_prefix(self) -> None:
        with agent_sandbox.run_directory() as root:
            assert not agent_sandbox.run_id(root).startswith("devbench-run-")
            assert root.name.endswith(agent_sandbox.run_id(root))


class TestTheCredentialCacheDirectories:
    @pytest.mark.unit
    def test_the_default_is_the_cache_directory_of_git_under_the_home_directory(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        assert agent_sandbox.credential_cache_directories(home, {}) == [home / ".cache" / "git" / "credential"]

    @pytest.mark.unit
    def test_an_absolute_cache_home_that_differs_adds_its_directory(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        cache = tmp_path.resolve() / "cache"
        found = agent_sandbox.credential_cache_directories(home, {"XDG_CACHE_HOME": str(cache)})
        assert found == [home / ".cache" / "git" / "credential", cache / "git" / "credential"]

    @pytest.mark.unit
    @pytest.mark.parametrize("configured", ["", "relative/cache", "HOME"], ids=["empty", "relative", "same"])
    def test_an_empty_relative_or_equal_cache_home_adds_nothing(self, tmp_path: Path, configured: str) -> None:
        home = tmp_path.resolve() / "home"
        value = str(home / ".cache") if configured == "HOME" else configured
        found = agent_sandbox.credential_cache_directories(home, {"XDG_CACHE_HOME": value})
        assert found == [home / ".cache" / "git" / "credential"]

    @pytest.mark.unit
    def test_the_literal_of_the_relative_location_exists_once_in_the_module(self) -> None:
        source = Path(agent_sandbox.__file__).read_text(encoding="utf-8")
        assert source.count('".cache/git/credential"') == 1

    @pytest.mark.unit
    def test_missing_directories_are_made_owner_only_with_every_missing_parent(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        cache = tmp_path.resolve() / "xdg"
        env = {"XDG_CACHE_HOME": str(cache)}
        made = agent_sandbox.ensure_credential_cache_directories(home, env)
        assert made == agent_sandbox.credential_cache_directories(home, env)
        for directory in made:
            assert directory.is_dir()
            assert list(directory.iterdir()) == []
        for directory in (home / ".cache", home / ".cache" / "git", home / ".cache" / "git" / "credential"):
            assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        for directory in (cache / "git", cache / "git" / "credential"):
            assert stat.S_IMODE(directory.stat().st_mode) == 0o700

    @pytest.mark.unit
    def test_an_existing_directory_and_its_mode_are_left_alone(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        existing = home / ".cache" / "git" / "credential"
        existing.mkdir(parents=True)
        (home / ".cache").chmod(0o755)
        existing.chmod(0o755)
        (existing / "socket-placeholder").write_text("x", encoding="utf-8")
        agent_sandbox.ensure_credential_cache_directories(home, {})
        assert stat.S_IMODE(existing.stat().st_mode) == 0o755
        assert stat.S_IMODE((home / ".cache").stat().st_mode) == 0o755
        assert (existing / "socket-placeholder").exists()

    @pytest.mark.unit
    def test_a_directory_reached_through_a_link_is_left_as_it_is(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        real = tmp_path.resolve() / "real-cache"
        real.mkdir(mode=0o755)
        (home / ".cache" / "git").mkdir(parents=True)
        (home / ".cache" / "git" / "credential").symlink_to(real)
        agent_sandbox.ensure_credential_cache_directories(home, {})
        assert stat.S_IMODE(real.stat().st_mode) == 0o755

    @pytest.mark.unit
    def test_the_directory_of_the_other_credential_cache_is_never_made(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        agent_sandbox.ensure_credential_cache_directories(home, {})
        assert not (home / ".git-credential-cache").exists()

    @pytest.mark.unit
    def test_a_path_that_is_a_file_is_a_plain_sentence_naming_the_path(self, tmp_path: Path) -> None:
        home = tmp_path.resolve() / "home"
        (home / ".cache" / "git").mkdir(parents=True)
        blocker = home / ".cache" / "git" / "credential"
        blocker.write_text("not a directory", encoding="utf-8")
        with pytest.raises(ValueError, match=re.escape(str(blocker))) as caught:
            agent_sandbox.ensure_credential_cache_directories(home, {})
        assert "not a directory" in str(caught.value)

    @pytest.mark.unit
    def test_a_directory_that_cannot_be_made_is_a_plain_sentence_with_the_reason(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path.resolve() / "home"
        home.mkdir()

        def _refuse(self: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False) -> None:
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(Path, "mkdir", _refuse)
        with pytest.raises(ValueError, match=r"Permission denied") as caught:
            agent_sandbox.ensure_credential_cache_directories(home, {})
        assert str(home / ".cache") in str(caught.value)

    @pytest.mark.unit
    @pytest.mark.parametrize("system", PLATFORMS)
    def test_after_the_directories_exist_every_hidden_path_inside_a_writable_one_exists_and_is_a_directory(
        self, tmp_path: Path, system: str
    ) -> None:
        """No hidden location under a writable root is absent, so none can be created and listened in by a command."""
        layout = _paths(tmp_path)
        env = _environment(tmp_path, XDG_CACHE_HOME=str(tmp_path.resolve() / "xdg-cache"))
        agent_sandbox.ensure_credential_cache_directories(layout["home"], env)
        policy = _policy(tmp_path, system, env=env)
        filesystem = policy["sandbox"]["filesystem"]
        writable = [Path(path) for path in filesystem["allowWrite"]]
        inside = [
            Path(hidden)
            for hidden in filesystem["denyRead"]
            if any(Path(hidden) == root or root in Path(hidden).parents for root in writable)
        ]
        assert inside
        for hidden in inside:
            assert hidden.is_dir(), hidden
