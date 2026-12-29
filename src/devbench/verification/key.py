"""The verification key: one digest of everything that decides whether a past run still holds.

A key is the SHA-256 of a canonical JSON document holding the key version, the repository, the tier, the worktree tree
of the code state, the command list, the contents of every key file and the declared excludes. A request for the fast
tier that ran a selector adds two digests, ``select`` (the declared selector text) and ``selected`` (the lines it
printed); no other request has either name. The unit, the branch, the HEAD commit, the host, the devbench version and
the timeouts are not in it, so a record made for one unit serves any other on the same code state.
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
class Selection:
    """What a selector was and printed, as the two digests that join the key of the request it served."""

    select_sha256: str
    selected_sha256: str


def describe_selection(select: str, lines: Sequence[str]) -> Selection:
    """The digests of the declared selector text and of the lines it printed, as a canonical JSON array."""
    return Selection(
        select_sha256=hashlib.sha256(select.encode("utf-8")).hexdigest(), selected_sha256=_sha256_of_json(list(lines))
    )


@dataclass(frozen=True)
class KeyComponents:
    """What a key was made from, kept in the record so a reader can see why two runs did not share one.

    ``key_files`` holds ``(path, sha256)`` sorted by path; the digest is ``None`` for a file that is absent.
    ``select_sha256`` and ``selected_sha256`` are set only for a request that ran a selector.
    """

    staged_tree: str
    worktree_tree: str
    commands_sha256: str
    key_files: tuple[tuple[str, str | None], ...]
    exclude_sha256: str
    select_sha256: str | None = None
    selected_sha256: str | None = None

    def to_document(self) -> dict[str, object]:
        document: dict[str, object] = {
            "staged_tree": self.staged_tree,
            "worktree_tree": self.worktree_tree,
            "commands_sha256": self.commands_sha256,
            "key_files": [{"path": path, "sha256": digest} for path, digest in self.key_files],
            "exclude_sha256": self.exclude_sha256,
        }
        if self.select_sha256 is not None and self.selected_sha256 is not None:
            document["select_sha256"] = self.select_sha256
            document["selected_sha256"] = self.selected_sha256
        return document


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
    selection: Selection | None = None,
) -> VerificationKey:
    """Compute the key of ``tier`` for ``repo`` at ``state``.

    Args:
        repo: Canonical ``org/repo`` name.
        tier: The tier name.
        state: The code state; its worktree tree joins the key and its staged tree is only recorded.
        toplevel: The repository top level that ``key_files`` are relative to.
        commands: The commands that run, after any selection was substituted; their order is part of the key.
        key_files: Repo-relative files whose contents join the key; an absent file counts as absent, not as empty.
        exclude: The declared exclude globs; their order is not part of the key.
        selection: The digests of the selector and of its output, for a request that ran one; they are added to the
            key under ``select`` and ``selected``, and a request without one has neither name.

    Raises:
        CodeStateError: A key file is not a regular file (a directory, a pipe, a device) or could not be read.
    """
    components = KeyComponents(
        staged_tree=state.staged_tree,
        worktree_tree=state.worktree_tree,
        commands_sha256=_sha256_of_json(list(commands)),
        key_files=tuple((name, _file_sha256(toplevel, name)) for name in sorted(key_files)),
        exclude_sha256=_sha256_of_json(sorted(exclude)),
        select_sha256=None if selection is None else selection.select_sha256,
        selected_sha256=None if selection is None else selection.selected_sha256,
    )
    document: dict[str, object] = {
        "key_version": VERIFICATION_KEY_VERSION,
        "repo": repo,
        "tier": tier,
        "state_tree": components.worktree_tree,
        "commands": components.commands_sha256,
        "key_files": [{"path": path, "sha256": digest} for path, digest in components.key_files],
        "exclude": components.exclude_sha256,
    }
    if selection is not None:
        document["select"] = selection.select_sha256
        document["selected"] = selection.selected_sha256
    return VerificationKey(digest=_sha256_of_json(document), components=components)
