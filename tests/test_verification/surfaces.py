"""Render the surfaces that "off means unchanged" pins, as text, for the goldens and the tests that compare with them.

Each renderer returns the text of one file in ``goldens/``. The goldens were rendered from the commit before the
feature, so a rendering that equals its golden proves the surface did not move. To regenerate them from another tree
(a clean clone of that commit), run this file with that tree's ``src`` and ``tests`` on the path and compare::

    PYTHONPATH=<tree>/src:<tree>/tests python surfaces.py <output directory>
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest import mock

from suite_support import make_env

GOLDENS_DIR = Path(__file__).with_name("goldens")
CLI_TIMEOUT_SECONDS = 120
UNIT_ID = "EX-F1-S1-T1"
REPO = "org/repo-a"
CHECKOUT_DIRECTORY = "repo-a"
WORKSPACE_PLACEHOLDER = "<workspace>"
COMMANDS_WITH_HELP = (
    "run-tests",
    "read-unit",
    "get-diff",
    "check-manifest-scope",
    "git-ops",
    "git-ops-finalize",
    "mark-done",
    "config-resolve",
)
_UNIT_MARKDOWN = f"""# {UNIT_ID}: Sample Task

## Status: in-progress

## Target Repository

- **Repo:** `{REPO}`

## Description

Seeded for the verification tests.

## Dependencies

| ID | Title | Status |
|----|-------|--------|
| none | | |

## Changes Manifest

| File | Change |
|------|--------|
| `src/app.py` | add |

## Comments
"""
_BACKLOG_MARKDOWN = f"""# Backlog

## Full Work Unit Index

| ID | Title | Type | Status | Dependencies | Repo | File Path |
|----|-------|------|--------|--------------|------|-----------|
| {UNIT_ID} | Sample Task | Task | in-progress | None | {REPO} | `backlog/{UNIT_ID}.md` |
"""
_BASE_CONFIG = f"repos:\n  {REPO}:\n    checkout_directory: {CHECKOUT_DIRECTORY}\n    default_branch: main\n"
_FAKE_PYTEST = '#!/bin/sh\necho "fake pytest: $*"\nexit "${FAKE_PYTEST_EXIT:-0}"\n'


@dataclass(frozen=True)
class CliResult:
    exit_code: int
    stdout: str
    stderr: str

    def render(self, *, replace: Mapping[str, str] | None = None) -> str:
        """The exit code, standard output and standard error as one text; each ``replace`` key becomes its value."""
        text = f"exit: {self.exit_code}\n--- stdout ---\n{self.stdout}\n--- stderr ---\n{self.stderr}\n"
        for old, new in (replace or {}).items():
            text = text.replace(old, new)
        return text


def cli_in_process(argv: Sequence[str]) -> CliResult:
    """Run ``devbench <argv>`` in this process and capture what it prints."""
    from devbench import cli

    out, err = io.StringIO(), io.StringIO()
    with (
        mock.patch.object(sys, "argv", ["devbench", *argv]),
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
    ):
        exit_code = cli.main()
    return CliResult(exit_code, out.getvalue(), err.getvalue())


@dataclass(frozen=True)
class Workspace:
    """A devbench workspace on disk: one repository checkout, one unit, a config and the environment to run it in."""

    root: Path
    checkout: Path
    unit_file: Path
    config_file: Path
    env: dict[str, str]

    def run(self, *args: str, path_prefix: Path | None = None, env: Mapping[str, str] | None = None) -> CliResult:
        """Run ``devbench <args>`` as a subprocess in the workspace."""
        child_env = {**self.env, **(env or {})}
        if path_prefix is not None:
            child_env["PATH"] = f"{path_prefix}{os.pathsep}{child_env['PATH']}"
        completed = subprocess.run(
            [sys.executable, "-m", "devbench", *args],
            capture_output=True,
            text=True,
            env=child_env,
            cwd=self.root,
            check=False,
            timeout=CLI_TIMEOUT_SECONDS,
        )
        return CliResult(completed.returncode, completed.stdout, completed.stderr)


def build_workspace(root: Path, *, checkout_source: Path | None = None, extra_config: str = "") -> Workspace:
    """Seed a workspace under ``root``; the checkout is ``checkout_source`` (linked) or an empty directory."""
    (root / "backlog" / "config").mkdir(parents=True)
    unit_file = root / "backlog" / f"{UNIT_ID}.md"
    unit_file.write_text(_UNIT_MARKDOWN, encoding="utf-8")
    (root / "BACKLOG.md").write_text(_BACKLOG_MARKDOWN, encoding="utf-8")
    config_file = root / "backlog" / "config" / "devbench.yaml"
    config_file.write_text(_BASE_CONFIG + extra_config, encoding="utf-8")
    checkout = root / CHECKOUT_DIRECTORY
    if checkout_source is None:
        checkout.mkdir()
    else:
        checkout.symlink_to(checkout_source)
    env = {key: value for key, value in make_env(os.environ).items() if not key.startswith("DEVBENCH_")}
    env.update(
        {
            "DEVBENCH_WORKSPACE_ROOT": str(root),
            "DEVBENCH_CONFIG_PATH": str(config_file),
            "DEVBENCH_CLAUDE_MODEL": "test-model",
        }
    )
    return Workspace(root=root, checkout=checkout, unit_file=unit_file, config_file=config_file, env=env)


def tree_root() -> Path:
    """The root of the tree ``devbench`` is imported from."""
    spec = importlib.util.find_spec("devbench")
    assert spec is not None and spec.origin is not None
    return Path(spec.origin).parents[2]


def _plain(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        value = {field.name: getattr(value, field.name) for field in dataclasses.fields(value)}
    elif hasattr(value, "__slots__"):
        value = {name: getattr(value, name) for name in value.__slots__}
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, set | frozenset):
        return sorted((_plain(item) for item in value), key=repr)
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    return value


def render_config(config: object, *, ignore: Sequence[str] = ()) -> str:
    """A config object as sorted JSON, without the top-level fields named in ``ignore``."""
    plain = _plain(config)
    for name in ignore:
        plain.pop(name, None)
    return json.dumps(plain, indent=2, sort_keys=True) + "\n"


def render_default_runtime_config(*, ignore: Sequence[str] = ()) -> str:
    from devbench.config_loader import RuntimeConfig

    return render_config(RuntimeConfig(), ignore=ignore)


def render_sample_runtime_config(*, ignore: Sequence[str] = ()) -> str:
    from devbench.config_loader import load_runtime_config

    return render_config(load_runtime_config(tree_root() / "sample-config.yaml", {}), ignore=ignore)


def render_in_workspace(
    argv: Sequence[str], *, makefile: str | None = None, pytest_exit: int | None = None, extra_config: str = ""
) -> str:
    """Render ``devbench <argv>`` run in a fresh workspace, its checkout holding ``makefile`` and a fake pytest."""
    with tempfile.TemporaryDirectory() as raw:
        workspace = build_workspace(Path(raw).resolve(), extra_config=extra_config)
        if makefile is not None:
            (workspace.checkout / "Makefile").write_text(makefile, encoding="utf-8")
        fake_bin = workspace.root / "bin"
        fake_bin.mkdir()
        fake_pytest = fake_bin / "pytest"
        fake_pytest.write_text(_FAKE_PYTEST, encoding="utf-8")
        fake_pytest.chmod(0o755)
        env = {} if pytest_exit is None else {"FAKE_PYTEST_EXIT": str(pytest_exit)}
        result = workspace.run(*argv, path_prefix=fake_bin, env=env)
        return result.render(replace={str(workspace.root): WORKSPACE_PLACEHOLDER})


def _render_static(argv: Sequence[str]) -> str:
    return cli_in_process(argv).render()


RENDERERS: dict[str, Callable[[], str]] = {
    "usage.txt": lambda: _render_static([]),
    "help.txt": lambda: _render_static(["--help"]),
    "unknown-command.txt": lambda: _render_static(["no-such-command"]),
    **{f"help-{name}.txt": functools.partial(_render_static, [name, "--help"]) for name in COMMANDS_WITH_HELP},
    "runtime-config.json": render_default_runtime_config,
    "sample-config.json": render_sample_runtime_config,
    "read-unit.txt": lambda: render_in_workspace(["read-unit", UNIT_ID]),
    "read-unit-strip-comments.txt": lambda: render_in_workspace(["read-unit", "--strip-comments", UNIT_ID]),
    "run-tests-make.txt": lambda: render_in_workspace(
        ["run-tests", UNIT_ID], makefile="test:\n\t@echo make test ran\n"
    ),
    "run-tests-no-output.txt": lambda: render_in_workspace(["run-tests", UNIT_ID], makefile="test:\n\t@true\n"),
    "run-tests-pytest.txt": lambda: render_in_workspace(["run-tests", UNIT_ID]),
    "run-tests-failing.txt": lambda: render_in_workspace(["run-tests", UNIT_ID], pytest_exit=3),
    "run-tests-unit-not-found.txt": lambda: render_in_workspace(["run-tests", "EX-NO-SUCH-UNIT"]),
}


def _prepare_script_environment(directory: Path) -> None:
    """Point ``devbench`` at a private workspace, as ``tests/conftest.py`` does, before it is first imported."""
    config = directory / "devbench.yaml"
    config.write_text(_BASE_CONFIG, encoding="utf-8")
    os.environ["DEVBENCH_WORKSPACE_ROOT"] = str(directory)
    os.environ["DEVBENCH_CONFIG_PATH"] = str(config)
    os.environ["DEVBENCH_CLAUDE_MODEL"] = "test-model"
    os.environ["DEVBENCH_LOG_FILE"] = str(directory / "orchestrator.log")
    os.environ.pop("DEVBENCH_SESSION_NAME", None)


def main(argv: Sequence[str]) -> int:
    (output,) = argv
    destination = Path(output)
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as raw:
        _prepare_script_environment(Path(raw))
        for name, render in RENDERERS.items():
            (destination / name).write_text(render(), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
