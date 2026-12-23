#!/usr/bin/env bash
# install-gitleaks.sh -- install the gitleaks release that devbench pins.
#
# devbench scans everything it pushes with gitleaks and refuses to push when the scanner is
# missing or is any other version (docs/git-ops-modes.md, "Secret scan before every push"). This
# is the one installer, for operator machines and for CI (`make install-gitleaks`).
#
# The version and the SHA-256 of each release tarball come from src/devbench/constants.py
# (GITLEAKS_VERSION and the four GITLEAKS_SHA256_* constants), read through tools/read_constant.py,
# so no version or checksum is written anywhere else. The script
#   1. maps `uname -s` and `uname -m` to the release asset,
#   2. downloads the tarball,
#   3. refuses it unless its SHA-256 equals the constant for that asset,
#   4. refuses the binary unless `gitleaks version` prints the pin,
#   5. only then installs it.
# Any refusal exits non-zero with `install-gitleaks: <reason>` on stderr and installs nothing.
#
# Environment:
#   GITLEAKS_DEST            required; the directory to install `gitleaks` into
#                            (`make install-gitleaks` defaults it to ~/.local/bin)
#   GITLEAKS_DOWNLOAD_BASE   optional; release download base URL, default the gitleaks GitHub
#                            releases (tests point it at a local file:// directory)
#   GITLEAKS_CONSTANTS_FILE  optional; the constants module to read, default
#                            src/devbench/constants.py (tests point it at a temporary file)
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DOWNLOAD_BASE="${GITLEAKS_DOWNLOAD_BASE:-https://github.com/gitleaks/gitleaks/releases/download}"
CONSTANTS_FILE="${GITLEAKS_CONSTANTS_FILE:-$REPO_ROOT/src/devbench/constants.py}"

die() {
  printf 'install-gitleaks: %s\n' "$*" >&2
  exit 1
}

read_constant() {
  (cd "$REPO_ROOT" && uv run --locked --quiet python tools/read_constant.py "$1" --path "$CONSTANTS_FILE") ||
    die "cannot read $1 from $CONSTANTS_FILE"
}

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d ' ' -f 1
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | cut -d ' ' -f 1
  else
    die "neither sha256sum nor shasum is on PATH, so the download cannot be verified"
  fi
}

DEST="${GITLEAKS_DEST:-}"
[[ -n "$DEST" ]] || die "GITLEAKS_DEST is not set; name the directory to install gitleaks into (make install-gitleaks sets it)"

os_name="$(uname -s)"
machine="$(uname -m)"
case "$os_name/$machine" in
  Linux/x86_64) asset=linux_x64 checksum_constant=GITLEAKS_SHA256_LINUX_X64 ;;
  Linux/aarch64) asset=linux_arm64 checksum_constant=GITLEAKS_SHA256_LINUX_ARM64 ;;
  Darwin/x86_64) asset=darwin_x64 checksum_constant=GITLEAKS_SHA256_DARWIN_X64 ;;
  Darwin/arm64) asset=darwin_arm64 checksum_constant=GITLEAKS_SHA256_DARWIN_ARM64 ;;
  *) die "unsupported platform $os_name/$machine (supported: Linux x86_64 and aarch64, Darwin x86_64 and arm64)" ;;
esac

version="$(read_constant GITLEAKS_VERSION)"
expected="$(read_constant "$checksum_constant")"
tarball="gitleaks_${version}_${asset}.tar.gz"
url="${DOWNLOAD_BASE}/v${version}/${tarball}"

workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT

curl --fail --silent --show-error --location --output "$workdir/$tarball" "$url" ||
  die "download of $url failed"

actual="$(sha256_of "$workdir/$tarball")"
[[ "$actual" == "$expected" ]] ||
  die "SHA-256 mismatch for $tarball: expected $expected, actual $actual"

tar -xzf "$workdir/$tarball" -C "$workdir" gitleaks || die "cannot extract gitleaks from $tarball"

reported="$("$workdir/gitleaks" version)" || die "the downloaded gitleaks did not run: 'gitleaks version' failed"
reported="${reported#v}"
[[ "$reported" == "$version" ]] ||
  die "the downloaded gitleaks reports version $reported, but the pin is $version"

mkdir -p "$DEST" || die "cannot create $DEST"
install -m 0755 "$workdir/gitleaks" "$DEST/gitleaks" || die "cannot install gitleaks into $DEST"

echo "install-gitleaks: installed gitleaks $version to $DEST/gitleaks"
case ":$PATH:" in
  *":$DEST:"*) ;;
  *) echo "install-gitleaks: $DEST is not on PATH; add it so devbench finds gitleaks" >&2 ;;
esac
