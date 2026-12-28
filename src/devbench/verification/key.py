"""The verification key: one digest of everything that decides whether a past run still holds.

A key is the SHA-256 of a canonical JSON document holding the key version, the repository, the tier, the worktree tree
of the code state, the command list, the contents of every key file and the declared excludes. The unit, the branch,
the HEAD commit, the host, the devbench version and the timeouts are not in it, so a record made for one unit serves
any other on the same code state.
"""

import hashlib
import json
import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from devbench.constants import VERIFICATION_KEY_VERSION
from devbench.verification.state import CodeState, CodeStateError


@dataclass(frozen=True)
class KeyComponents:
    """What a key was made from, kept in the record so a reader can see why two runs did not share one.

    ``key_files`` holds ``(path, sha256)`` sorted by path; the digest is ``None`` for a file that is absent.
    """

    staged_tree: str
    worktree_tree: str
    commands_sha256: str
    key_files: tuple[tuple[str, str | None], ...]
    exclude_sha256: str

    def to_document(self) -> dict[str, object]:
        return {
            "staged_tree": self.staged_tree,
            "worktree_tree": self.worktree_tree,
            "commands_sha256": self.commands_sha256,
            "key_files": [{"path": path, "sha256": digest} for path, digest in self.key_files],
            "exclude_sha256": self.exclude_sha256,
        }


@dataclass(frozen=True)
class VerificationKey:
    digest: str
    components: KeyComponents


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _sha256_of_json(value: object) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _file_sha256(toplevel: Path, name: str) -> str | None:
    """The SHA-256 of the regular file ``name`` under ``toplevel``; ``None`` when there is no such file.

    The file is opened without blocking and checked once opened, so a pipe, a device or a directory is refused
    and never waited on or read.

    Raises:
        CodeStateError: The path is not a regular file, or it could not be read.
    """
    path = toplevel / name
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CodeStateError(f"Key file '{name}' could not be read: {exc.strerror}.") from exc
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise CodeStateError(f"Key file '{name}' is not a regular file.")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError as exc:
        raise CodeStateError(f"Key file '{name}' could not be read: {exc.strerror}.") from exc
    finally:
        os.close(descriptor)


def compute_key(
    *,
    repo: str,
    tier: str,
    state: CodeState,
    toplevel: Path,
    commands: Sequence[str],
    key_files: Sequence[str],
    exclude: Sequence[str],
) -> VerificationKey:
    """Compute the key of ``tier`` for ``repo`` at ``state``.

    Args:
        repo: Canonical ``org/repo`` name.
        tier: The tier name.
        state: The code state; its worktree tree joins the key and its staged tree is only recorded.
        toplevel: The repository top level that ``key_files`` are relative to.
        commands: The declared commands; their order is part of the key.
        key_files: Repo-relative files whose contents join the key; an absent file counts as absent, not as empty.
        exclude: The declared exclude globs; their order is not part of the key.

    Raises:
        CodeStateError: A key file is not a regular file (a directory, a pipe, a device) or could not be read.
    """
    components = KeyComponents(
        staged_tree=state.staged_tree,
        worktree_tree=state.worktree_tree,
        commands_sha256=_sha256_of_json(list(commands)),
        key_files=tuple((name, _file_sha256(toplevel, name)) for name in sorted(key_files)),
        exclude_sha256=_sha256_of_json(sorted(exclude)),
    )
    document = {
        "key_version": VERIFICATION_KEY_VERSION,
        "repo": repo,
        "tier": tier,
        "state_tree": components.worktree_tree,
        "commands": components.commands_sha256,
        "key_files": [{"path": path, "sha256": digest} for path, digest in components.key_files],
        "exclude": components.exclude_sha256,
    }
    return VerificationKey(digest=_sha256_of_json(document), components=components)
