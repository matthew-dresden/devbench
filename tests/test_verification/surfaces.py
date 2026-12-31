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
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest import mock

import suite_support
from suite_support import make_env

GOLDENS_DIR = Path(__file__).with_name("goldens")
CLI_TIMEOUT_SECONDS = 120
UNIT_ID = "EX-F1-S1-T1"
REPO = "org/repo-a"
CHECKOUT_DIRECTORY = "repo-a"
WORKSPACE_PLACEHOLDER = "<workspace>"
# A report heads each window column with the time that window starts, which is the time of the rendering when the
# workspace has no log; the renderings below hold this placeholder, of the same width, instead.
WINDOW_START = re.compile(r"\b(All-time|Session|This run) \d\d-\d\d \d\d:\d\d\b")
WINDOW_START_PLACEHOLDER = "MM-DD hh:mm"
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


def _drop_field(plain: dict[str, Any], name: str) -> None:
    """Remove the field ``name`` from ``plain``: a dotted name (``git_ops.push_after_commit``) removes that nested key
    only, and a name that is absent is ignored."""
    head, _, rest = name.partition(".")
    if not rest:
        plain.pop(head, None)
        return
    child = plain.get(head)
    if isinstance(child, dict):
        _drop_field(child, rest)


def render_config(config: object, *, ignore: Sequence[str] = ()) -> str:
    """A config object as sorted JSON, without the fields named in ``ignore``; a dotted name names a nested field."""
    plain = _plain(config)
    for name in ignore:
        _drop_field(plain, name)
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


def without_window_start(text: str) -> str:
    """``text`` with the time that heads each column of a report replaced by its placeholder, and nothing else."""
    return WINDOW_START.sub(rf"\1 {WINDOW_START_PLACEHOLDER}", text)


def render_report_once() -> str:
    """``report --once`` in a fresh workspace: one unit in progress, no orchestrator log yet."""
    return without_window_start(render_in_workspace(["report", "--once"]))


def stored_snapshot_text(workspace: Workspace) -> str:
    """The report that ``write-snapshot`` stored in ``workspace``, in the form of its golden."""
    stored = json.loads((workspace.root / ".devbench" / "report-snapshot.json").read_text(encoding="utf-8"))
    return without_window_start(stored["report_text"].replace(str(workspace.root), WORKSPACE_PLACEHOLDER)) + "\n"


def render_report_snapshot() -> str:
    """The text that ``write-snapshot`` stores for a fresh workspace, which the command gives an empty log."""
    with tempfile.TemporaryDirectory() as raw:
        workspace = build_workspace(Path(raw).resolve())
        written = workspace.run("write-snapshot")
        if written.exit_code != 0:
            raise RuntimeError(f"write-snapshot exited {written.exit_code}: {written.stderr}")
        return stored_snapshot_text(workspace)


GIT_OPS_MANIFEST_PATH = "src/app.py"
GIT_OPS_UNIT_BRANCH = f"backlog/{UNIT_ID.lower()}"
GIT_OPS_SHARED_BRANCH = "feat/combined"
GIT_OPS_MESSAGE = "commit the unit"
_COMMIT_METHODS = ("commit_local", "commit_and_push")
_ORIGIN_STATES = ("absent", "behind", "current")
_SHA = re.compile(r"\b[0-9a-f]{40}\b")
_TIME_STAMP = re.compile(r"^\[[^\]\n]+\] ")
_LOG_TIME = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ", re.MULTILINE)


class _Calls:
    """The calls of one rendering in order, one line each; ``named`` maps a temporary path to its placeholder."""

    def __init__(self, named: Mapping[Path, str]) -> None:
        self._named = named
        self._lines: list[str] = []

    def add(self, line: str) -> None:
        self._lines.append(line)

    def render(self) -> str:
        text = "\n".join(self._lines)
        for path, placeholder in self._named.items():
            text = text.replace(str(path), placeholder)
        return _SHA.sub("<sha>", text)


def _keywords(kwargs: Mapping[str, Any]) -> str:
    """The keyword arguments of a recorded call as ``name=value`` text, sorted by name."""
    return " ".join(
        f"{name}={value if isinstance(value, Path) else repr(value)}" for name, value in sorted(kwargs.items())
    )


def _recorded_run_command(label: str, real: Callable[..., Any], calls: _Calls) -> Callable[..., Any]:
    def recorded(command: Sequence[str], **kwargs: Any) -> Any:
        calls.add(f"run_command[{label}] {list(command)!r} {_keywords(kwargs)}")
        return real(command, **kwargs)

    return recorded


def _prepare_commit_scenario(
    root: Path, *, branch: str, change: bool, stage_all: bool, origin: str | None
) -> tuple[Path, Path]:
    """A bare origin and its clone on ``branch``, with the manifest file committed, and the edit the scenario makes."""
    from test_integration.conftest import commit_file, git, make_bare_origin

    pair = make_bare_origin(root)
    git(pair.clone, "checkout", "-q", "-b", branch)
    commit_file(pair.clone, GIT_OPS_MANIFEST_PATH, "first\n", "add the manifest file")
    if origin in ("behind", "current"):
        git(pair.clone, "push", "-q", "origin", branch)
    if origin == "behind":
        commit_file(pair.clone, "later.txt", "later\n", "commit after the push")
    if change:
        (pair.clone / GIT_OPS_MANIFEST_PATH).write_text("second\n", encoding="utf-8")
        if stage_all:
            (pair.clone / "untracked.txt").write_text("untracked\n", encoding="utf-8")
        else:
            git(pair.clone, "add", GIT_OPS_MANIFEST_PATH)
    return pair.bare, pair.clone


def render_commit_calls(method: str, *, change: bool = True, stage_all: bool = False, origin: str | None = None) -> str:
    """The calls ``method`` makes on a real repository, in order, and the repository after it.

    The scenario is a clone of a local bare origin on a branch of its own, with ``src/app.py`` committed. ``change``
    edits that file (staged, or left to the method when ``stage_all``), ``origin`` is where the branch is on the
    origin when there is nothing to commit. Every ``GitOpsService._git`` call, every ``run_command`` call of
    ``devbench.github.git_ops`` and of ``devbench.verification.state``, the staged secret scan and the push (replaced
    by recorders, so no scanner or broker runs) are listed in the order they happen, then the subject of the last
    commit and the porcelain status. Temporary paths and commit ids are replaced by placeholders.
    """
    assert method in _COMMIT_METHODS
    from devbench.github import git_ops

    branch = GIT_OPS_SHARED_BRANCH if stage_all else GIT_OPS_UNIT_BRANCH
    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw).resolve()
        bare, clone = _prepare_commit_scenario(root, branch=branch, change=change, stage_all=stage_all, origin=origin)
        calls = _Calls({clone: "<clone>", bare: "<origin>", root: "<root>"})
        service = git_ops.GitOpsService()
        real_git = git_ops.GitOpsService._git

        def recorded_git(self: Any, args: list[str], cwd: Path, **kwargs: Any) -> Any:
            calls.add(f"_git {args!r} {_keywords({'cwd': cwd, **kwargs})}")
            return real_git(self, args, cwd, **kwargs)

        def recorded_scan(self: Any, repo_path: Path) -> None:
            calls.add(f"_refuse_staged_secrets cwd={repo_path}")

        def recorded_push(self: Any, repo: str, repo_path: Path, name: str) -> None:
            calls.add(f"push_branch {repo} {name}")

        with (
            mock.patch.object(git_ops, "validate_repo", lambda repo: None),
            mock.patch.object(git_ops.GitOpsService, "_git", recorded_git),
            mock.patch.object(git_ops.GitOpsService, "_refuse_staged_secrets", recorded_scan),
            mock.patch.object(git_ops.GitOpsService, "push_branch", recorded_push),
            mock.patch.object(git_ops, "run_command", _recorded_run_command("git_ops", git_ops.run_command, calls)),
            mock.patch(
                "devbench.verification.state.run_command",
                _recorded_run_command("state", _state_run_command(), calls),
            ),
        ):
            getattr(service, method)(
                REPO,
                clone,
                branch,
                GIT_OPS_MESSAGE,
                manifest_files=None if stage_all else [GIT_OPS_MANIFEST_PATH],
                stage_all=stage_all,
            )
        for command in (["log", "-1", "--format=%s"], ["status", "--porcelain"]):
            shown = subprocess.run(["git", "-C", str(clone), *command], capture_output=True, text=True, check=True)
            calls.add(f"git {' '.join(command)}:\n{shown.stdout.rstrip()}")
        return calls.render() + "\n"


def _state_run_command() -> Callable[..., Any]:
    from devbench.verification import state

    return state.run_command


def render_deferred_git_ops() -> str:
    """``git-ops`` in single-branch deferred mode, as a subprocess, with the unit's audit comments.

    The checkout is a clone with the manifest file staged on the shared branch, and a fake scanner stands in for
    gitleaks. The rendering is the exit code, standard output and standard error, then the comment lines of the unit
    with their time stamps removed.
    """
    from test_integration.conftest import git, make_bare_origin, write_fake_scanner

    from devbench.constants import GITLEAKS_VERSION

    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw).resolve()
        pair = make_bare_origin(root)
        git(pair.clone, "checkout", "-q", "-b", GIT_OPS_SHARED_BRANCH)
        (pair.clone / GIT_OPS_MANIFEST_PATH).parent.mkdir()
        (pair.clone / GIT_OPS_MANIFEST_PATH).write_text("first\n", encoding="utf-8")
        git(pair.clone, "add", GIT_OPS_MANIFEST_PATH)
        shared = f"git_ops:\n  single_branch: {GIT_OPS_SHARED_BRANCH}\n  defer_pr: true\n  push_after_commit: false\n"
        workspace = build_workspace(root / "workspace", checkout_source=pair.clone, extra_config=shared)
        scanner_dir = root / "scanner"
        scanner_dir.mkdir()
        write_fake_scanner(scanner_dir, version=GITLEAKS_VERSION, scan_stderr="INF scanned the staged changes.")
        result = workspace.run("git-ops", UNIT_ID, path_prefix=scanner_dir)
        comments = workspace.unit_file.read_text(encoding="utf-8").partition("## Comments\n")[2]
        stamped = "\n".join(_TIME_STAMP.sub("[<time>] ", line) for line in comments.splitlines() if line.strip())
        rendered = _LOG_TIME.sub("<time> ", result.render(replace={str(workspace.root): WORKSPACE_PLACEHOLDER}))
        return f"{rendered}--- unit comments ---\n{stamped}\n".replace(str(workspace.root), WORKSPACE_PLACEHOLDER)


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
    "git-ops-commit-local-staged.txt": functools.partial(render_commit_calls, "commit_local"),
    "git-ops-commit-local-clean.txt": functools.partial(render_commit_calls, "commit_local", change=False),
    "git-ops-commit-and-push-staged.txt": functools.partial(render_commit_calls, "commit_and_push"),
    "git-ops-commit-and-push-finalize.txt": functools.partial(render_commit_calls, "commit_and_push", stage_all=True),
    **{
        f"git-ops-commit-and-push-origin-{state}.txt": functools.partial(
            render_commit_calls, "commit_and_push", change=False, origin=state
        )
        for state in _ORIGIN_STATES
    },
    "git-ops-deferred.txt": render_deferred_git_ops,
    "report-once.txt": render_report_once,
    "report-snapshot.txt": render_report_snapshot,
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
    suite_support.TEMPLATES.discard()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
