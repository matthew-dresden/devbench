"""Let git choose the identity of every commit a test repository makes.

The operator's Claude Code settings install a commit guard into every git
process a session starts, pytest's included. The guard refuses a commit whose
author or committer is not the identity its policy expects for that folder, so
a test that sets its own identity is refused. Git resolves the expected
identity through the same policy, so a test that lets git choose passes.

``ensure_identity`` therefore writes nothing where git already resolves an
identity. It writes the fallback only for a key git cannot resolve, which is
the case on a CI runner with no global configuration. The module never reads,
sets or clears a ``GIT_*`` variable and never weakens a hook.

Call ``ensure_identity`` after ``git init`` (or ``git clone``) and before the
first commit, merge, tag, rebase, ``commit-tree`` or ``stash``. A clone does
not copy its source's local configuration, so each clone needs its own call.
"""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Final

FALLBACK_NAME: Final = "Test"
FALLBACK_EMAIL: Final = "test@example.invalid"
IDENTITY_KEYS: Final = ("user.name", "user.email")

_FALLBACKS: Final = dict(zip(IDENTITY_KEYS, (FALLBACK_NAME, FALLBACK_EMAIL), strict=True))

# ``git config --get`` exits 0 when the key resolves and 1 when it is unset.
_EXIT_RESOLVED: Final = 0
_EXIT_UNSET: Final = 1


def _git_config_get(repo: Path, key: str, env: Mapping[str, str] | None) -> subprocess.CompletedProcess[str]:
    """Run ``git -C <repo> config --get <key>``; the one place a test replaces to simulate an unset key."""
    return subprocess.run(
        ["git", "-C", str(repo), "config", "--get", key],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def resolved_identity(repo: Path, env: Mapping[str, str] | None = None) -> dict[str, str | None]:
    """Return the value git resolves for each identity key in *repo*, or ``None`` for an unset key.

    ``git config --get`` run with ``-C <repo>`` honours the global file, the
    ``GIT_CONFIG_*`` pairs and ``includeIf "gitdir:..."`` sections, so the value
    is the one a plain ``git commit`` in *repo* would use. *env* is the
    environment git runs with; ``None`` means the process environment.

    Raises ``RuntimeError`` naming the key and repository when git exits with
    anything other than 0 or 1. A missing ``git`` binary raises the
    ``FileNotFoundError`` from ``subprocess`` unchanged.
    """
    resolved: dict[str, str | None] = {}
    for key in IDENTITY_KEYS:
        result = _git_config_get(repo, key, env)
        if result.returncode == _EXIT_RESOLVED:
            resolved[key] = result.stdout.strip()
        elif result.returncode == _EXIT_UNSET:
            resolved[key] = None
        else:
            raise RuntimeError(
                f"git config --get {key} failed in {repo} (exit {result.returncode}): {result.stderr.strip()}"
            )
    return resolved


def ensure_identity(repo: Path, env: Mapping[str, str] | None = None) -> None:
    """Write the fallback identity into *repo*'s config for each key git does not resolve.

    A key that resolves is left alone, so where the operator's guard is active
    (git resolves both keys) this writes nothing. *env* is the environment git
    runs with, for callers that run git with a controlled environment.
    """
    for key, value in resolved_identity(repo, env).items():
        if value is None:
            # stderr is not captured: on failure git's own message reaches the test output next to the traceback.
            subprocess.run(["git", "-C", str(repo), "config", key, _FALLBACKS[key]], env=env, check=True)
