"""AC-81: scripts/install-gitleaks.sh verifies the release checksum before it installs anything.

Every test runs the real script as a subprocess. The release is a local directory reached
through a ``file://`` download base, holding a fake tarball whose ``gitleaks`` prints a chosen
version. The pinned version and the four checksums come from a temporary constants file, so no
network is touched and no real gitleaks version or checksum appears in this file.
"""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import tarfile
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "install-gitleaks.sh"
PINNED_VERSION = "1.2.3"
CHECKSUM_CONSTANTS = (
    "GITLEAKS_SHA256_LINUX_X64",
    "GITLEAKS_SHA256_LINUX_ARM64",
    "GITLEAKS_SHA256_DARWIN_X64",
    "GITLEAKS_SHA256_DARWIN_ARM64",
)
# (uname -s, uname -m, release asset suffix, constant holding that asset's checksum)
PLATFORMS = [
    ("Linux", "x86_64", "linux_x64", "GITLEAKS_SHA256_LINUX_X64"),
    ("Linux", "aarch64", "linux_arm64", "GITLEAKS_SHA256_LINUX_ARM64"),
    ("Darwin", "x86_64", "darwin_x64", "GITLEAKS_SHA256_DARWIN_X64"),
    ("Darwin", "arm64", "darwin_arm64", "GITLEAKS_SHA256_DARWIN_ARM64"),
]
UNMAPPED_PLATFORMS = [("Linux", "riscv64"), ("Linux", "arm64"), ("Darwin", "aarch64"), ("FreeBSD", "x86_64")]
OTHER_SHA256 = "0" * 64


@dataclass(frozen=True)
class Harness:
    """Paths and environment for one installer run."""

    root: Path
    dest: Path
    env: dict[str, str]

    def run(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(SCRIPT)], capture_output=True, text=True, env=self.env, cwd=REPO_ROOT, check=False)


def _write_executable(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _make_tarball(release_dir: Path, version: str, asset: str, printed_version: str) -> Path:
    """Write ``v<version>/gitleaks_<version>_<asset>.tar.gz`` holding a ``gitleaks`` that prints ``printed_version``."""
    staging = release_dir / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    binary = staging / "gitleaks"
    _write_executable(binary, f"#!/bin/sh\necho {printed_version}\n")
    tag_dir = release_dir / f"v{version}"
    tag_dir.mkdir(parents=True, exist_ok=True)
    tarball = tag_dir / f"gitleaks_{version}_{asset}.tar.gz"
    with tarfile.open(tarball, "w:gz") as archive:
        archive.add(binary, arcname="gitleaks")
    return tarball


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_constants(path: Path, checksums: dict[str, str]) -> None:
    lines = [f'GITLEAKS_VERSION: str = "{PINNED_VERSION}"']
    lines += [f'{name}: str = "{checksums.get(name, OTHER_SHA256)}"' for name in CHECKSUM_CONSTANTS]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_uname_shim(bin_dir: Path, system: str, machine: str) -> None:
    _write_executable(
        bin_dir / "uname",
        f'#!/bin/sh\ncase "$1" in -s) echo {system};; -m) echo {machine};; *) echo {system};; esac\n',
    )


def _build(
    tmp_path: Path,
    *,
    system: str,
    machine: str,
    asset: str | None,
    constant: str | None,
    printed_version: str = PINNED_VERSION,
    checksum_override: str | None = None,
) -> Harness:
    """Stage a release, a constants file and a ``uname`` shim for one platform."""
    release_dir = tmp_path / "release"
    release_dir.mkdir()
    checksums: dict[str, str] = {}
    if asset is not None and constant is not None:
        tarball = _make_tarball(release_dir, PINNED_VERSION, asset, printed_version)
        checksums[constant] = checksum_override or _sha256(tarball)
    constants = tmp_path / "constants.py"
    _write_constants(constants, checksums)
    bin_dir = tmp_path / "shim"
    bin_dir.mkdir()
    _write_uname_shim(bin_dir, system, machine)
    dest = tmp_path / "dest"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GITLEAKS_DOWNLOAD_BASE": f"file://{release_dir}",
        "GITLEAKS_CONSTANTS_FILE": str(constants),
        "GITLEAKS_DEST": str(dest),
    }
    env.pop("VIRTUAL_ENV", None)
    return Harness(root=tmp_path, dest=dest, env=env)


def _installed(dest: Path) -> list[str]:
    return sorted(p.name for p in dest.iterdir()) if dest.exists() else []


@pytest.mark.unit
class TestInstallGitleaks:
    @pytest.mark.parametrize(("system", "machine", "asset", "constant"), PLATFORMS)
    def test_installs_the_asset_for_each_supported_platform(
        self, tmp_path: Path, system: str, machine: str, asset: str, constant: str
    ) -> None:
        harness = _build(tmp_path, system=system, machine=machine, asset=asset, constant=constant)

        result = harness.run()

        assert result.returncode == 0, result.stderr
        installed = harness.dest / "gitleaks"
        assert os.access(installed, os.X_OK)
        printed = subprocess.run([str(installed), "version"], capture_output=True, text=True, check=True)
        assert printed.stdout.strip() == PINNED_VERSION
        assert _installed(harness.dest) == ["gitleaks"]

    def test_leading_v_in_the_binary_version_is_accepted(self, tmp_path: Path) -> None:
        harness = _build(
            tmp_path,
            system="Linux",
            machine="x86_64",
            asset="linux_x64",
            constant="GITLEAKS_SHA256_LINUX_X64",
            printed_version=f"v{PINNED_VERSION}",
        )

        result = harness.run()

        assert result.returncode == 0, result.stderr
        assert _installed(harness.dest) == ["gitleaks"]

    def test_checksum_mismatch_names_both_values_and_installs_nothing(self, tmp_path: Path) -> None:
        harness = _build(
            tmp_path,
            system="Linux",
            machine="x86_64",
            asset="linux_x64",
            constant="GITLEAKS_SHA256_LINUX_X64",
            checksum_override=OTHER_SHA256,
        )
        tarball = tmp_path / "release" / f"v{PINNED_VERSION}" / f"gitleaks_{PINNED_VERSION}_linux_x64.tar.gz"

        result = harness.run()

        assert result.returncode != 0
        assert result.stderr.startswith("install-gitleaks: ")
        assert f"expected {OTHER_SHA256}" in result.stderr
        assert f"actual {_sha256(tarball)}" in result.stderr
        assert _installed(harness.dest) == []

    @pytest.mark.parametrize(("system", "machine"), UNMAPPED_PLATFORMS)
    def test_unmapped_platform_names_the_pair_and_installs_nothing(
        self, tmp_path: Path, system: str, machine: str
    ) -> None:
        harness = _build(tmp_path, system=system, machine=machine, asset=None, constant=None)

        result = harness.run()

        assert result.returncode != 0
        assert result.stderr.startswith("install-gitleaks: ")
        assert f"{system}/{machine}" in result.stderr
        assert _installed(harness.dest) == []

    def test_binary_printing_another_version_fails_and_installs_nothing(self, tmp_path: Path) -> None:
        harness = _build(
            tmp_path,
            system="Darwin",
            machine="arm64",
            asset="darwin_arm64",
            constant="GITLEAKS_SHA256_DARWIN_ARM64",
            printed_version="9.9.9",
        )

        result = harness.run()

        assert result.returncode != 0
        assert result.stderr.startswith("install-gitleaks: ")
        assert "9.9.9" in result.stderr
        assert PINNED_VERSION in result.stderr
        assert _installed(harness.dest) == []

    def test_missing_release_asset_fails_loudly(self, tmp_path: Path) -> None:
        harness = _build(
            tmp_path, system="Linux", machine="x86_64", asset="linux_x64", constant="GITLEAKS_SHA256_LINUX_X64"
        )
        (tmp_path / "release" / f"v{PINNED_VERSION}" / f"gitleaks_{PINNED_VERSION}_linux_x64.tar.gz").unlink()

        result = harness.run()

        assert result.returncode != 0
        assert "install-gitleaks: download of file://" in result.stderr
        assert _installed(harness.dest) == []

    def test_missing_destination_setting_fails_before_any_download(self, tmp_path: Path) -> None:
        harness = _build(
            tmp_path, system="Linux", machine="x86_64", asset="linux_x64", constant="GITLEAKS_SHA256_LINUX_X64"
        )
        env = {k: v for k, v in harness.env.items() if k != "GITLEAKS_DEST"}

        result = subprocess.run([str(SCRIPT)], capture_output=True, text=True, env=env, cwd=REPO_ROOT, check=False)

        assert result.returncode != 0
        assert "GITLEAKS_DEST" in result.stderr

    def test_unreadable_constants_file_fails_loudly(self, tmp_path: Path) -> None:
        harness = _build(
            tmp_path, system="Linux", machine="x86_64", asset="linux_x64", constant="GITLEAKS_SHA256_LINUX_X64"
        )
        (tmp_path / "constants.py").unlink()

        result = harness.run()

        assert result.returncode != 0
        assert "constants.py" in result.stderr
        assert _installed(harness.dest) == []

    def test_make_target_runs_the_installer_with_the_destination(self) -> None:
        dry_run = subprocess.run(
            ["make", "-n", "install-gitleaks", "GITLEAKS_DEST=/somewhere/bin"],
            capture_output=True,
            text=True,
            cwd=REPO_ROOT,
            check=False,
        )

        assert dry_run.returncode == 0, dry_run.stderr
        assert "scripts/install-gitleaks.sh" in dry_run.stdout
        assert "GITLEAKS_DEST=/somewhere/bin" in dry_run.stdout.replace('"', "")

    def test_make_target_defaults_the_destination_to_the_user_bin_directory(self) -> None:
        env = {**os.environ, "HOME": "/home/someone"}
        dry_run = subprocess.run(
            ["make", "-n", "install-gitleaks"], capture_output=True, text=True, cwd=REPO_ROOT, env=env, check=False
        )

        assert dry_run.returncode == 0, dry_run.stderr
        assert "/home/someone/.local/bin" in dry_run.stdout
