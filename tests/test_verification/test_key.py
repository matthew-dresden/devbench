"""The verification key: what is hashed, so that a changed input is a new key and an unrelated one is not."""

from __future__ import annotations

import dataclasses
import errno
import hashlib
import inspect
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from suite_support import scrubbed_child_env
from test_integration.conftest import git
from test_verification.conftest import ODD_KEY_FILES, bounded

from devbench.verification import key
from devbench.verification.key import KeyComponents, compute_key
from devbench.verification.state import CodeState, CodeStateError, compute_code_state

STATE = CodeState(staged_tree="1" * 40, worktree_tree="2" * 40)
BASE: dict[str, Any] = {
    "repo": "org/repo",
    "tier": "full",
    "state": STATE,
    "commands": ("make lint", "make test"),
    "key_files": (),
    "exclude": (),
}


def digest_of(toplevel: Path, **changes: Any) -> str:
    return compute_key(toplevel=toplevel, **{**BASE, **changes}).digest


def real_digest(repo: Path, **changes: Any) -> str:
    state = compute_code_state(repo, [])
    return digest_of(repo, **{"state": state, **changes})


def test_a_staged_file_changes_the_key(tmp_repo_dir: Path) -> None:
    before = real_digest(tmp_repo_dir)

    (tmp_repo_dir / "added.txt").write_text("added\n", encoding="utf-8")
    git(tmp_repo_dir, "add", "added.txt")

    assert real_digest(tmp_repo_dir) != before


def test_an_unstaged_edit_changes_the_key(tmp_repo_dir: Path) -> None:
    before = real_digest(tmp_repo_dir)

    (tmp_repo_dir / "README.md").write_text("# Edited\n", encoding="utf-8")

    assert real_digest(tmp_repo_dir) != before


def test_an_untracked_file_changes_the_key(tmp_repo_dir: Path) -> None:
    before = real_digest(tmp_repo_dir)

    (tmp_repo_dir / "untracked.txt").write_text("untracked\n", encoding="utf-8")

    assert real_digest(tmp_repo_dir) != before


def test_a_key_file_change_changes_the_key(tmp_repo_dir: Path) -> None:
    exclude_file = tmp_repo_dir / ".git" / "info" / "exclude"
    exclude_file.write_text(exclude_file.read_text(encoding="utf-8") + "uv.lock\n", encoding="utf-8")
    (tmp_repo_dir / "uv.lock").write_text("lock one\n", encoding="utf-8")
    tree_before = compute_code_state(tmp_repo_dir, [])
    before = real_digest(tmp_repo_dir, key_files=("uv.lock",))

    (tmp_repo_dir / "uv.lock").write_text("lock two\n", encoding="utf-8")

    assert compute_code_state(tmp_repo_dir, []) == tree_before
    assert real_digest(tmp_repo_dir, key_files=("uv.lock",)) != before


def test_an_absent_key_file_differs_from_an_empty_one(tmp_path: Path) -> None:
    absent = compute_key(toplevel=tmp_path, **{**BASE, "key_files": ("uv.lock",)})
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    empty = compute_key(toplevel=tmp_path, **{**BASE, "key_files": ("uv.lock",)})

    assert absent.digest != empty.digest
    assert absent.components.key_files == (("uv.lock", None),)
    assert empty.components.key_files == (("uv.lock", hashlib.sha256(b"").hexdigest()),)


@pytest.mark.parametrize("kind", list(ODD_KEY_FILES))
def test_a_key_file_that_cannot_be_digested_is_refused_by_name(tmp_path: Path, kind: str) -> None:
    make, reason = ODD_KEY_FILES[kind]
    make(tmp_path / "uv.lock")

    with bounded(), pytest.raises(CodeStateError, match=f"Key file 'uv.lock' {reason}"):
        compute_key(toplevel=tmp_path, **{**BASE, "key_files": ("uv.lock",)})


def test_a_key_file_that_fails_while_it_is_read_is_refused_by_name_and_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "uv.lock").write_text("pinned", encoding="utf-8")
    opened: list[int] = []

    def fail_to_read(handle: Any, algorithm: str) -> None:
        opened.append(handle.fileno())
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(key.hashlib, "file_digest", fail_to_read)

    refusal = "Key file 'uv.lock' could not be read: Input/output error"
    with pytest.raises(CodeStateError, match=refusal):
        compute_key(toplevel=tmp_path, **{**BASE, "key_files": ("uv.lock",)})

    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(opened[0])


def test_a_key_file_that_links_to_a_regular_file_is_digested_by_its_content(tmp_path: Path) -> None:
    (tmp_path / "real.lock").write_text("pinned", encoding="utf-8")
    (tmp_path / "uv.lock").symlink_to("real.lock")

    result = compute_key(toplevel=tmp_path, **{**BASE, "key_files": ("uv.lock",)})

    assert result.components.key_files == (("uv.lock", hashlib.sha256(b"pinned").hexdigest()),)


@pytest.mark.parametrize(
    "commands",
    [
        ("make lint", "make test", "make docs"),
        ("make lint", "make testing"),
        ("make test", "make lint"),
        ("make lint make test",),
        ("make lint",),
    ],
    ids=["a-command-added", "a-command-edited", "the-order-changed", "two-joined-into-one", "a-command-removed"],
)
def test_the_command_list_changes_the_key(tmp_path: Path, commands: tuple[str, ...]) -> None:
    assert digest_of(tmp_path, commands=commands) != digest_of(tmp_path)


def test_the_same_inputs_make_the_same_key(tmp_path: Path) -> None:
    assert digest_of(tmp_path) == digest_of(tmp_path, commands=list(BASE["commands"]))


def test_tier_changes_the_key(tmp_path: Path) -> None:
    assert digest_of(tmp_path, tier="fast") != digest_of(tmp_path)


def test_repo_changes_the_key(tmp_path: Path) -> None:
    assert digest_of(tmp_path, repo="org/other") != digest_of(tmp_path)


def test_exclude_changes_the_key(tmp_path: Path) -> None:
    assert digest_of(tmp_path, exclude=("generated/**",)) != digest_of(tmp_path)
    assert digest_of(tmp_path, exclude=("generated/**", "dist/**")) != digest_of(tmp_path, exclude=("generated/**",))


def test_the_order_of_excludes_and_key_files_does_not_change_the_key(tmp_path: Path) -> None:
    assert digest_of(tmp_path, exclude=("a/**", "b/**")) == digest_of(tmp_path, exclude=("b/**", "a/**"))
    assert digest_of(tmp_path, key_files=("a.lock", "b.lock")) == digest_of(tmp_path, key_files=("b.lock", "a.lock"))


def test_key_version_changes_the_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = digest_of(tmp_path)

    monkeypatch.setattr(key, "VERIFICATION_KEY_VERSION", key.VERIFICATION_KEY_VERSION + 1)

    assert digest_of(tmp_path) != before


def test_the_staged_tree_is_recorded_but_does_not_change_the_key(tmp_path: Path) -> None:
    other = CodeState(staged_tree="3" * 40, worktree_tree=STATE.worktree_tree)

    assert digest_of(tmp_path, state=other) == digest_of(tmp_path)
    assert compute_key(toplevel=tmp_path, **{**BASE, "state": other}).components.staged_tree == "3" * 40


def test_the_unit_id_does_not_change_the_key() -> None:
    assert set(inspect.signature(compute_key).parameters) == {
        "repo",
        "tier",
        "state",
        "toplevel",
        "commands",
        "key_files",
        "exclude",
        "selection",
    }
    assert {field.name for field in dataclasses.fields(KeyComponents)} == {
        "staged_tree",
        "worktree_tree",
        "commands_sha256",
        "key_files",
        "exclude_sha256",
        "select_sha256",
        "selected_sha256",
    }


def test_the_key_is_stable_across_processes(tmp_path: Path) -> None:
    (tmp_path / "uv.lock").write_text("lock\n", encoding="utf-8")
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "from devbench.verification.key import compute_key\n"
        "from devbench.verification.state import CodeState\n"
        "print(compute_key(toplevel=Path(sys.argv[1]), repo='org/repo', tier='full',\n"
        f"    state=CodeState('{STATE.staged_tree}', '{STATE.worktree_tree}'),\n"
        "    commands=('make lint', 'make test'), key_files=('uv.lock', 'absent.lock'),\n"
        "    exclude=('b/**', 'a/**')).digest)\n",
        encoding="utf-8",
    )

    digests = set()
    for seed in ("1", "2", "3"):
        env = {**scrubbed_child_env(os.environ), "PYTHONHASHSEED": seed}
        completed = subprocess.run(
            [sys.executable, str(probe), str(tmp_path)], capture_output=True, text=True, env=env, check=True
        )
        digests.add(completed.stdout.strip())

    assert digests == {digest_of(tmp_path, key_files=("uv.lock", "absent.lock"), exclude=("b/**", "a/**"))}
