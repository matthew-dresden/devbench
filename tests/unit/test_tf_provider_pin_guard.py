"""Unit tests for `tools.tf_provider_pin_guard`.

Builds small Terraform trees under ``tmp_path`` and asserts the guard reports
each policy violation (non-exact constraint, missing lock, lock version at or
after the cutoff, unofficial ``zh:`` hash, missing platform hashes, version not
in the table), accepts a compliant tree, rebuilds the table from lock files
through an injected fetcher, and holds the repository's real tree to the policy.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import tf_provider_pin_guard as guard

REPO_ROOT = Path(__file__).resolve().parents[2]
CUTOFF = "2026-12-05T00:00:00Z"
PIN = "6.75.0"
LATE_PIN = "6.76.0"
ADDRESS = "hashicorp/aws"

# Distinct, syntactically valid SHA-256 hex digests, one per official zip.
PLATFORM_ZIPS = {
    f"terraform-provider-aws_{PIN}_{platform}.zip": f"{index:064x}"
    for index, platform in enumerate(
        ["linux_amd64", "linux_arm64", "darwin_arm64", "darwin_amd64", "windows_amd64"], start=1
    )
}
LATE_ZIPS = {
    f"terraform-provider-aws_{LATE_PIN}_{platform}.zip": f"{index:064x}"
    for index, platform in enumerate(["linux_amd64", "linux_arm64", "darwin_arm64", "darwin_amd64"], start=101)
}
MANIFEST_SUM = "a" * 64
REQUIRED_ZH = [f"zh:{PLATFORM_ZIPS[f'terraform-provider-aws_{PIN}_{p}.zip']}" for p in guard.REQUIRED_PLATFORMS]
H1 = [f"h1:platform-{n}=" for n in range(4)]

TABLE = {
    "cutoff": CUTOFF,
    "providers": {
        ADDRESS: {
            PIN: {
                "published_at": "2026-12-03T20:04:31Z",
                "sha256sums_url": "https://example.test/sums",
                "sha256sums": PLATFORM_ZIPS,
            },
            LATE_PIN: {
                "published_at": "2026-12-06T10:00:00Z",
                "sha256sums_url": "https://example.test/sums",
                "sha256sums": LATE_ZIPS,
            },
        }
    },
}


def tf_text(version: str = f"= {PIN}", extra: str = "") -> str:
    return (
        "terraform {\n  required_providers {\n    aws = {\n"
        f'      source  = "hashicorp/aws"\n      version = "{version}"\n    }}\n'
        f"{extra}  }}\n}}\n"
    )


def lock_text(version: str = PIN, hashes: list[str] | None = None) -> str:
    rendered = ",\n    ".join(f'"{h}"' for h in (H1 + REQUIRED_ZH if hashes is None else hashes))
    return (
        f'provider "registry.terraform.io/hashicorp/aws" {{\n  version     = "{version}"\n'
        f'  constraints = "{version}"\n  hashes = [\n    {rendered},\n  ]\n}}\n'
    )


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """A compliant repository: one module directory with an exact pin and a matching lock."""
    (tmp_path / "provider-checksums.json").write_text(json.dumps(TABLE), encoding="utf-8")
    module = tmp_path / "infra" / "terraform" / "modules" / "network"
    module.mkdir(parents=True)
    (module / "main.tf").write_text(tf_text(), encoding="utf-8")
    (module / guard.LOCK_NAME).write_text(lock_text(), encoding="utf-8")
    return tmp_path


def run_check(root: Path) -> list[str]:
    return guard.check(root, root / "provider-checksums.json")


def module_dir(root: Path) -> Path:
    return root / "infra" / "terraform" / "modules" / "network"


@pytest.mark.unit
class TestCompliantTree:
    def test_exact_pin_with_matching_lock_passes(self, tree: Path) -> None:
        assert run_check(tree) == []

    def test_comments_do_not_hide_or_invent_providers(self, tree: Path) -> None:
        (module_dir(tree) / "main.tf").write_text(
            '# aws = { source = "hashicorp/aws", version = ">= 1" }\n' + tf_text() + '/* version = ">= 2" */\n',
            encoding="utf-8",
        )
        assert run_check(tree) == []

    def test_directory_without_terraform_files_is_ignored(self, tree: Path) -> None:
        (tree / "docs").mkdir()
        (tree / "docs" / "notes.md").write_text("no terraform here", encoding="utf-8")
        assert run_check(tree) == []


@pytest.mark.unit
class TestViolations:
    @pytest.mark.parametrize("constraint", [">= 5.70", "~> 6.0", "6.75.0", ">= 5.70, <= 6.75.0", "= 6.75"])
    def test_non_exact_constraint_fails(self, tree: Path, constraint: str) -> None:
        (module_dir(tree) / "main.tf").write_text(tf_text(constraint), encoding="utf-8")
        violations = run_check(tree)
        assert any("is not an exact '= X.Y.Z' pin" in v and repr(constraint) in v for v in violations)

    def test_provider_without_version_fails(self, tree: Path) -> None:
        (module_dir(tree) / "main.tf").write_text(
            'terraform {\n  required_providers {\n    aws = {\n      source = "hashicorp/aws"\n    }\n  }\n}\n',
            encoding="utf-8",
        )
        assert any("constraint None is not an exact" in v for v in run_check(tree))

    def test_legacy_string_constraint_fails(self, tree: Path) -> None:
        (module_dir(tree) / "main.tf").write_text(
            'terraform {\n  required_providers {\n    aws = ">= 5.0"\n  }\n}\n', encoding="utf-8"
        )
        assert any("provider hashicorp/aws constraint '>= 5.0' is not an exact" in v for v in run_check(tree))

    def test_second_provider_with_loose_constraint_fails_even_when_first_is_exact(self, tree: Path) -> None:
        extra = '    random = {\n      source  = "hashicorp/random"\n      version = ">= 3.0"\n    }\n'
        (module_dir(tree) / "main.tf").write_text(tf_text(extra=extra), encoding="utf-8")
        assert any("hashicorp/random" in v and "not an exact" in v for v in run_check(tree))

    def test_missing_lock_fails(self, tree: Path) -> None:
        (module_dir(tree) / guard.LOCK_NAME).unlink()
        assert run_check(tree) == [f"infra/terraform/modules/network: missing {guard.LOCK_NAME}"]

    def test_terragrunt_unit_without_lock_fails(self, tree: Path) -> None:
        unit = tree / "infra" / "terragrunt" / "network"
        unit.mkdir(parents=True)
        (unit / "terragrunt.hcl").write_text(
            'terraform {\n  source = "${get_repo_root()}/infra/terraform/modules/network"\n}\n', encoding="utf-8"
        )
        assert run_check(tree) == [f"infra/terragrunt/network: missing {guard.LOCK_NAME}"]

    def test_terragrunt_unit_with_valid_lock_passes(self, tree: Path) -> None:
        unit = tree / "infra" / "terragrunt" / "network"
        unit.mkdir(parents=True)
        (unit / "terragrunt.hcl").write_text('terraform {\n  source = "x"\n}\n', encoding="utf-8")
        (unit / guard.LOCK_NAME).write_text(lock_text(), encoding="utf-8")
        assert run_check(tree) == []

    def test_terragrunt_unit_with_a_nested_block_before_source_still_needs_a_lock(self, tree: Path) -> None:
        unit = tree / "infra" / "terragrunt" / "network"
        unit.mkdir(parents=True)
        (unit / "terragrunt.hcl").write_text(
            'terraform {\n  extra_arguments "retry" {\n    commands = ["init"]\n  }\n  source = "x"\n}\n',
            encoding="utf-8",
        )
        assert run_check(tree) == [f"infra/terragrunt/network: missing {guard.LOCK_NAME}"]

    def test_terragrunt_nested_source_attribute_is_not_a_unit(self, tree: Path) -> None:
        root_dir = tree / "infra" / "terragrunt"
        root_dir.mkdir(parents=True)
        (root_dir / "terragrunt.hcl").write_text(
            'terraform {\n  before_hook "x" {\n    source = "y"\n  }\n}\n', encoding="utf-8"
        )
        assert run_check(tree) == []

    def test_terragrunt_root_without_terraform_source_is_not_a_unit(self, tree: Path) -> None:
        root_dir = tree / "infra" / "terragrunt"
        root_dir.mkdir(parents=True)
        (root_dir / "terragrunt.hcl").write_text('remote_state {\n  backend = "s3"\n}\n', encoding="utf-8")
        assert run_check(tree) == []

    def test_lock_version_published_after_cutoff_fails(self, tree: Path) -> None:
        (module_dir(tree) / "main.tf").write_text(tf_text(f"= {LATE_PIN}"), encoding="utf-8")
        late_zh = [f"zh:{digest}" for digest in LATE_ZIPS.values()]
        (module_dir(tree) / guard.LOCK_NAME).write_text(lock_text(LATE_PIN, H1 + late_zh), encoding="utf-8")
        violations = run_check(tree)
        assert any(
            f"lock hashicorp/aws {LATE_PIN} was published 2026-12-06T10:00:00Z, on or after the cutoff" in v
            for v in violations
        )

    def test_lock_version_exactly_at_cutoff_fails(self, tree: Path) -> None:
        table = json.loads((tree / "provider-checksums.json").read_text(encoding="utf-8"))
        table["providers"][ADDRESS][PIN]["published_at"] = CUTOFF
        (tree / "provider-checksums.json").write_text(json.dumps(table), encoding="utf-8")
        assert any("on or after the cutoff" in v for v in run_check(tree))

    def test_zh_hash_absent_from_official_sums_fails(self, tree: Path) -> None:
        forged = f"zh:{'f' * 64}"
        (module_dir(tree) / guard.LOCK_NAME).write_text(lock_text(hashes=H1 + REQUIRED_ZH + [forged]), encoding="utf-8")
        assert run_check(tree) == [
            f"infra/terraform/modules/network: lock hashicorp/aws {PIN}: {forged} is not in the official SHA256SUMS"
        ]

    def test_lock_missing_a_required_platform_fails(self, tree: Path) -> None:
        (module_dir(tree) / guard.LOCK_NAME).write_text(lock_text(hashes=H1 + REQUIRED_ZH[:3]), encoding="utf-8")
        assert any("no zh: hash for darwin_amd64" in v for v in run_check(tree))

    def test_lock_with_too_few_h1_hashes_fails(self, tree: Path) -> None:
        (module_dir(tree) / guard.LOCK_NAME).write_text(lock_text(hashes=H1[:2] + REQUIRED_ZH), encoding="utf-8")
        assert any("fewer than 4 h1: hashes" in v for v in run_check(tree))

    def test_lock_version_not_in_table_fails(self, tree: Path) -> None:
        (module_dir(tree) / guard.LOCK_NAME).write_text(lock_text("6.1.0"), encoding="utf-8")
        violations = run_check(tree)
        assert any("lock hashicorp/aws 6.1.0 is not in the checksum table" in v for v in violations)
        assert any("differs from the exact pin 6.75.0" in v for v in violations)

    def test_lock_without_entry_for_pinned_provider_fails(self, tree: Path) -> None:
        (module_dir(tree) / guard.LOCK_NAME).write_text(
            'provider "registry.terraform.io/hashicorp/random" {\n  version = "3.0.0"\n}\n', encoding="utf-8"
        )
        assert any("lock file has no entry for hashicorp/aws (pinned 6.75.0)" in v for v in run_check(tree))

    def test_symlinked_directories_are_not_followed(self, tree: Path) -> None:
        loop = module_dir(tree) / "loop"
        loop.symlink_to(tree, target_is_directory=True)
        assert run_check(tree) == []

    def test_vendor_and_cache_directories_are_not_scanned(self, tree: Path) -> None:
        cache = module_dir(tree) / ".terraform" / "modules" / "dep"
        cache.mkdir(parents=True)
        (cache / "main.tf").write_text(tf_text(">= 1"), encoding="utf-8")
        assert run_check(tree) == []


@pytest.mark.unit
class TestTable:
    def test_missing_table_raises(self, tmp_path: Path) -> None:
        with pytest.raises(guard.TableError, match="cannot read checksum table"):
            guard.load_table(tmp_path / "absent.json")

    @pytest.mark.parametrize(
        "body",
        [
            '{"providers": {}}',
            '{"cutoff": "2026-12-05T00:00:00Z"}',
            '{"cutoff": "2026-12-05T00:00:00", "providers": {}}',
            '{"cutoff": "x", "providers": {}}',
        ],
    )
    def test_malformed_table_raises(self, tmp_path: Path, body: str) -> None:
        table = tmp_path / "t.json"
        table.write_text(body, encoding="utf-8")
        with pytest.raises(guard.TableError):
            guard.load_table(table)


@pytest.mark.unit
class TestMain:
    def test_main_returns_zero_and_is_quiet_on_a_compliant_tree(
        self, tree: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert guard.main(["--root", str(tree), "--table", "provider-checksums.json"]) == 0
        assert capsys.readouterr().err == ""

    def test_main_returns_one_and_names_each_violation(self, tree: Path, capsys: pytest.CaptureFixture[str]) -> None:
        (module_dir(tree) / guard.LOCK_NAME).unlink()
        assert guard.main(["--root", str(tree), "--table", "provider-checksums.json"]) == 1
        assert f"ERROR: infra/terraform/modules/network: missing {guard.LOCK_NAME}" in capsys.readouterr().err

    def test_main_returns_one_when_the_table_is_missing(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert guard.main(["--root", str(tmp_path)]) == 1
        assert "cannot read checksum table" in capsys.readouterr().err


TABLE_FOR_PIN_ONLY = {
    "cutoff": CUTOFF,
    "providers": {
        ADDRESS: {
            PIN: {
                "published_at": "2026-12-03T20:04:31Z",
                "sha256sums_url": f"https://releases.hashicorp.com/terraform-provider-aws/{PIN}/terraform-provider-aws_{PIN}_SHA256SUMS",
                "sha256sums": dict(
                    sorted({**PLATFORM_ZIPS, f"terraform-provider-aws_{PIN}_manifest.json": MANIFEST_SUM}.items())
                ),
            }
        }
    },
}


@pytest.mark.unit
class TestRefresh:
    def test_refresh_rebuilds_the_table_from_the_lock_files(self, tree: Path) -> None:
        requested: list[str] = []
        sums_body = (
            "\n".join(f"{digest}  {name}" for name, digest in PLATFORM_ZIPS.items())
            + f"\n{MANIFEST_SUM}  terraform-provider-aws_{PIN}_manifest.json\n"
        )
        registry = {
            "included": [
                {"type": "provider-versions", "attributes": {"version": PIN, "published-at": "2026-12-03T20:04:31Z"}},
                {"type": "other", "attributes": {"version": "9.9.9", "published-at": "2027-01-01T00:00:00Z"}},
            ]
        }

        def fetcher(url: str) -> bytes:
            requested.append(url)
            return json.dumps(registry).encode() if "registry.terraform.io" in url else sums_body.encode()

        (tree / "provider-checksums.json").write_text(json.dumps({"cutoff": CUTOFF, "providers": {}}), encoding="utf-8")
        guard.refresh_table(tree, tree / "provider-checksums.json", fetcher)
        rebuilt = json.loads((tree / "provider-checksums.json").read_text(encoding="utf-8"))
        assert rebuilt == TABLE_FOR_PIN_ONLY
        assert requested == [
            "https://registry.terraform.io/v2/providers/hashicorp/aws?include=provider-versions",
            f"https://releases.hashicorp.com/terraform-provider-aws/{PIN}/terraform-provider-aws_{PIN}_SHA256SUMS",
        ]
        assert run_check(tree) == []

    def test_refresh_without_any_lock_file_fails_loudly(self, tmp_path: Path) -> None:
        table = tmp_path / "provider-checksums.json"
        table.write_text(json.dumps({"cutoff": CUTOFF, "providers": {}}), encoding="utf-8")
        with pytest.raises(guard.TableError, match="nothing to refresh"):
            guard.refresh_table(tmp_path, table, lambda url: b"")

    def test_main_reports_a_refresh_fetch_failure_as_an_error(
        self, tree: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def failing_fetch(url: str, timeout_seconds: int) -> bytes:
            raise OSError(f"fetching {url} failed: offline")

        monkeypatch.setattr(guard, "fetch", failing_fetch)
        assert guard.main(["--root", str(tree), "--table", "provider-checksums.json", "--refresh"]) == 1
        assert "ERROR: fetching https://registry.terraform.io/v2/providers/hashicorp/aws" in capsys.readouterr().err

    def test_refresh_fails_when_the_registry_does_not_list_the_locked_version(self, tree: Path) -> None:
        registry = {
            "included": [{"type": "provider-versions", "attributes": {"version": "1.0.0", "published-at": "x"}}]
        }
        table_path = tree / "provider-checksums.json"
        with pytest.raises(guard.TableError, match=r"registry does not list hashicorp/aws 6\.75\.0"):
            guard.refresh_table(tree, table_path, lambda url: json.dumps(registry).encode())

    def test_refresh_fails_when_the_registry_reply_is_not_json(self, tree: Path) -> None:
        with pytest.raises(guard.TableError, match="not a provider-versions document"):
            guard.refresh_table(tree, tree / "provider-checksums.json", lambda url: b"<html>error</html>")

    def test_refresh_fails_when_the_official_sums_file_is_empty(self, tree: Path) -> None:
        registry = {"included": [{"type": "provider-versions", "attributes": {"version": PIN, "published-at": "x"}}]}

        def fetcher(url: str) -> bytes:
            return json.dumps(registry).encode() if "registry.terraform.io" in url else b"\n"

        with pytest.raises(guard.TableError, match="lists no files"):
            guard.refresh_table(tree, tree / "provider-checksums.json", fetcher)

    def test_refresh_rejects_a_lock_entry_that_is_not_a_registry_address(self, tree: Path) -> None:
        (module_dir(tree) / guard.LOCK_NAME).write_text(
            'provider "example" {\n  version = "1.0.0"\n}\n', encoding="utf-8"
        )
        with pytest.raises(guard.TableError, match="is not a registry address"):
            guard.refresh_table(tree, tree / "provider-checksums.json", lambda url: b"")

    def test_main_refresh_succeeds_through_the_cli(self, tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        registry = {
            "included": [
                {"type": "provider-versions", "attributes": {"version": PIN, "published-at": "2026-12-03T20:04:31Z"}}
            ]
        }
        timeouts: list[int] = []

        def fake_fetch(url: str, timeout_seconds: int) -> bytes:
            timeouts.append(timeout_seconds)
            return json.dumps(registry).encode() if "registry.terraform.io" in url else b"a" * 64 + b"  f.zip\n"

        monkeypatch.setattr(guard, "fetch", fake_fetch)
        assert (
            guard.main(
                ["--root", str(tree), "--table", "provider-checksums.json", "--refresh", "--timeout-seconds", "7"]
            )
            == 0
        )
        assert set(timeouts) == {7}
        rebuilt = json.loads((tree / "provider-checksums.json").read_text(encoding="utf-8"))
        assert rebuilt["providers"][ADDRESS][PIN]["published_at"] == "2026-12-03T20:04:31Z"

    @pytest.mark.parametrize("seconds", ["0", "-3", "abc"])
    def test_timeout_must_be_a_positive_number(self, seconds: str) -> None:
        with pytest.raises(SystemExit):
            guard.build_parser().parse_args(["--timeout-seconds", seconds])

    def test_third_party_sums_come_from_the_github_release(self) -> None:
        assert guard.sha256sums_url("integrations/github", "6.0.0") == (
            "https://github.com/integrations/terraform-provider-github/releases/download/v6.0.0/terraform-provider-github_6.0.0_SHA256SUMS"
        )

    def test_fetch_failure_is_loud(self) -> None:
        with pytest.raises(OSError, match=r"fetching https://127\.0\.0\.1:1/x failed"):
            guard.fetch("https://127.0.0.1:1/x", timeout_seconds=2)


@pytest.mark.unit
class TestRepository:
    def test_repository_tree_satisfies_the_provider_pin_policy(self) -> None:
        assert guard.check(REPO_ROOT, REPO_ROOT / guard.DEFAULT_TABLE) == []

    def test_repository_has_a_lock_next_to_every_terraform_directory(self) -> None:
        tf_dirs = {path.parent for path in (REPO_ROOT / "infra" / "terraform").rglob("*.tf")}
        assert tf_dirs, "expected Terraform directories under infra/terraform"
        assert all((directory / guard.LOCK_NAME).is_file() for directory in tf_dirs)
