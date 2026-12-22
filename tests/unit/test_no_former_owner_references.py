"""The repository holds no reference to its former owner.

The only mention that stays is the original copyright line in `LICENSE` and
`NOTICE`, which the Apache-2.0 license asks every redistribution to keep; a
second line for the current owner sits beside it. The former owner's name is
built from two halves so that this file does not hold it either.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
FORMER_OWNER = "cay" + "lent"
KEPT_COPYRIGHT = f"Copyright 2026 {FORMER_OWNER.capitalize()}"
CURRENT_COPYRIGHT = "Copyright 2026 Matthew Dresden"
COPYRIGHT_FILES = ("LICENSE", "NOTICE")


def _tracked_paths() -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=REPO_ROOT, check=True, capture_output=True).stdout
    paths = [path for path in out.decode("utf-8").split("\0") if path]
    assert "LICENSE" in paths and len(paths) > 100, "git ls-files returned too little to scan"
    return paths


def _text_lines(path: str) -> list[str]:
    data = (REPO_ROOT / path).read_bytes()
    if b"\0" in data:
        return []
    return data.decode("utf-8", errors="replace").splitlines()


def test_no_tracked_path_names_the_former_owner() -> None:
    offenders = [path for path in _tracked_paths() if FORMER_OWNER in path.lower()]
    assert not offenders, f"tracked paths name the former owner: {offenders[:10]}"


def test_no_tracked_text_line_names_the_former_owner() -> None:
    offenders: list[str] = []
    for path in _tracked_paths():
        for number, line in enumerate(_text_lines(path), start=1):
            if FORMER_OWNER not in line.lower():
                continue
            if path in COPYRIGHT_FILES and line.strip() == KEPT_COPYRIGHT:
                continue
            offenders.append(f"{path}:{number}")
    assert not offenders, f"{len(offenders)} lines name the former owner, first: {offenders[:10]}"


def test_copyright_files_keep_the_original_line_and_add_the_current_owner() -> None:
    for path in COPYRIGHT_FILES:
        stripped = [line.strip() for line in _text_lines(path)]
        assert KEPT_COPYRIGHT in stripped, f"{path} lost the original copyright line"
        assert CURRENT_COPYRIGHT in stripped, f"{path} has no copyright line for the current owner"
        assert stripped.index(CURRENT_COPYRIGHT) == stripped.index(KEPT_COPYRIGHT) + 1, (
            f"{path}: the current owner's line must follow the original line directly"
        )
