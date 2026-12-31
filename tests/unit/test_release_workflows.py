"""Contract tests for the release-automation files PR A, PR B and PR C deliver (spec 1, Section 10.1 row 5).

Static assertions over the workflows, ``Makefile``, ``pyproject.toml``,
``.pre-commit-config.yaml``, ``src/devbench/constants.py``, ``.github/yamllint.yml``,
``.github/dependabot.yml``, ``.github/CODEOWNERS`` and the docs that spec 1 PR A and PR B
create or extend, plus the AC-75 to AC-77 regression assertions that the EC2 removal of PR R
stays removed. PR B adds AC-21 (the ``merge-to-main`` workflow), AC-65 (Dependabot) and AC-66
(CODEOWNERS), and extends AC-41 to AC-43, AC-45, AC-61 and AC-62 to cover its files. PR C adds AC-25
(the ``[tool.semantic_release]`` block), AC-26 (the ``release`` workflow), AC-35 (the ``CHANGELOG.md``
history), AC-37 (no PSR dependency) and the release Makefile targets and docs, and extends AC-43, AC-45,
AC-56, AC-61, AC-62 and AC-64 to cover them.

Every expectation comes from the spec (Sections 4.2, 4.4, 4.5, 4.8, 5.1, 5.3, 5.4, 5.7, 6.4, 7.5, 8, 9.4,
10.7 and 14.3), cited by section or acceptance criterion (AC), never from the files under
test. Values the spec says must be derived are derived: the supported Python versions come
from the ``pyproject.toml`` classifiers, the gitleaks pin from ``constants.py``, the tool pins
from the ``Makefile``, the allowed commit types from ``pyproject.toml``.

Parsing: PyYAML for workflows and the pre-commit config (YAML 1.1 loads the key ``on`` as the
boolean ``True``, so triggers are read with ``doc.get("on", doc.get(True))``), ``tomllib`` for
``pyproject.toml``, ``ast`` for ``constants.py``, and regular expressions for the ``Makefile``
(its ``validate:`` prerequisite line, variables, ``.PHONY``, help lines and recipes).

Network: the actionlint fixture run (AC-40) executes the pinned tool through ``uvx`` exactly as
``make lint-workflows`` does, and like ``make validate`` its first run fetches the pinned tool.
``make lint-workflows`` itself (yamllint and actionlint through ``uvx``) and the
``uv run --locked`` calls behind the ``make -s print-*`` tests may also use the network on a
cold cache. The CI step scripts, the ``check-title`` recipe and the pre-push hook entry are run
for real against stubs and throwaway git repositories, never against the network.

The character U+2014 is built with ``chr(0x2014)`` and never typed.
"""

from __future__ import annotations

import ast
import functools
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import conventional_title as ct
import pytest
import release_ops
import yaml
from git_identity import ensure_identity

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
CONSTANTS_REL = "src/devbench/constants.py"
EM_DASH = chr(0x2014)
SUBPROCESS_TIMEOUT_SECONDS = 600

# ---------------------------------------------------------------------------
# Spec constants (each one cites where the spec states it)
# ---------------------------------------------------------------------------

# Section 4.2, 4.5 and 5.4: the workflow files PR A owns. Later PRs add more files, which the
# parametrised tests below discover from the directory.
PR_A_WORKFLOWS = ("ci.yml", "codeql-analysis.yml", "pr-title.yml")
# Section 4.3 and 9.3: the workflow PR B adds.
PR_B_WORKFLOWS = ("merge-to-main.yml",)
MERGE_WORKFLOW = "merge-to-main.yml"
# Section 4.4: the workflow PR C adds.
PR_C_WORKFLOWS = ("release.yml",)
RELEASE_WORKFLOW = "release.yml"

# Sections 1.2, 4.2 and 11.1: the complete `on:` mapping of each PR A workflow. A bare event such as
# `workflow_dispatch:` is the empty mapping; `types` lists are compared without regard to order.
# ci.yml and codeql-analysis.yml run for pull requests into any base and for pushes to main (11.1);
# ci.yml also runs on manual dispatch (1.2); pr-title.yml runs for pull requests into main only (4.2).
EXPECTED_TRIGGERS: dict[str, dict[str, dict[str, Any]]] = {
    "ci.yml": {
        "push": {"branches": ["main"]},
        "pull_request": {"types": ["opened", "reopened", "synchronize"]},
        "workflow_dispatch": {},
    },
    "codeql-analysis.yml": {
        "push": {"branches": ["main"]},
        "pull_request": {"types": ["opened", "reopened", "synchronize"]},
    },
    "pr-title.yml": {
        "pull_request": {"branches": ["main"], "types": ["edited", "opened", "reopened", "synchronize"]},
    },
    # Section 4.4: every push to main, and a manual dispatch that is a dry run unless told otherwise (D44).
    "release.yml": {
        "push": {"branches": ["main"]},
        "workflow_dispatch": {
            "inputs": {
                "dry_run": {
                    "description": "Print the planned release and change nothing",
                    "required": False,
                    "type": "boolean",
                    "default": True,
                },
            }
        },
    },
    # Section 4.3: manual dispatch only, with the two inputs of Section 14.4.
    "merge-to-main.yml": {
        "workflow_dispatch": {
            "inputs": {
                "pr": {
                    "description": "Number of the pull request to squash-merge into main",
                    "required": True,
                    "type": "number",
                },
                "dry_run": {
                    "description": "Run every check and print the planned commit, without merging",
                    "required": False,
                    "type": "boolean",
                    "default": False,
                },
            }
        },
    },
}

# Section 4.5 items 3 and 10: the job ids and their check names in ci.yml.
CI_JOB_NAMES = {
    "lint-ruff": "Lint (ruff)",
    "lint-bandit": "Lint (bandit)",
    "lint-no-duplicates": "Lint (no duplicates)",
    "format-check": "Format check",
    "typecheck": "Type check (mypy)",
    "python-versions": "Python versions",
    "tests": "Tests (Python ${{ matrix.python }})",
    "sandbox-proof-macos": "Sandbox proof (macOS)",
    "workflow-lint": "Workflow lint",
    "release-tools-tests": "Release tools tests",
    "secret-scan": "Secret scan (gitleaks)",
    "lockfile-check": "Lockfile up to date",
}

# Section 4.5: the make target each ci.yml job runs.
CI_JOB_MAKE_TARGETS = {
    "lint-ruff": ("lint-ruff",),
    "lint-bandit": ("lint-bandit",),
    "lint-no-duplicates": ("lint-no-duplicates",),
    "format-check": ("format-check",),
    "typecheck": ("typecheck",),
    "workflow-lint": ("lint-workflows",),
    "release-tools-tests": ("test-release-tools",),
    "lockfile-check": ("lock-check",),
    "tests": ("install-gitleaks", "install-sandbox-runtime", "test-coverage", "test-unit"),
    "sandbox-proof-macos": ("install-gitleaks", "install-sandbox-runtime"),
}

# Section 4.5 item 4 and the new jobs: the jobs that install the project with uv sync.
SYNC_JOBS = (
    "lint-ruff",
    "lint-bandit",
    "format-check",
    "typecheck",
    "release-tools-tests",
    "tests",
    "sandbox-proof-macos",
)

# The agent sandbox proof: the make target that installs the pinned runtime, the folder it installs into, the name of
# its pinned version constant, the package and the command the macOS job runs.
SANDBOX_RUNTIME_TARGET = "install-sandbox-runtime"
SANDBOX_RUNTIME_DIR = ".sandbox-runtime"
SANDBOX_RUNTIME_VERSION_CONSTANT = "SANDBOX_RUNTIME_VERSION"
SANDBOX_RUNTIME_PACKAGE = "@anthropic-ai/sandbox-runtime"
SANDBOX_PROOF_COMMAND = "uv run --locked pytest -m integration tests/test_integration/test_agent_cannot_push.py -q"
GITLEAKS_STEP = "Install the pinned gitleaks"
SANDBOX_PACKAGES_STEP = "Install the sandbox packages"
USER_NAMESPACES_STEP = "Allow unprivileged user namespaces for the sandbox proof"
SANDBOX_RUNTIME_STEP = "Install the pinned sandbox runtime"
SANDBOX_PROOF_STEP = "Sandbox proof"
# The three steps the `tests` job gains, directly after the gitleaks install and before its test steps.
TESTS_JOB_SANDBOX_STEPS = (SANDBOX_PACKAGES_STEP, USER_NAMESPACES_STEP, SANDBOX_RUNTIME_STEP)
# The named steps of the macOS proof job, in order.
MACOS_JOB_NAMED_STEPS = (GITLEAKS_STEP, SANDBOX_RUNTIME_STEP, SANDBOX_PROOF_STEP)
SANDBOX_PACKAGES = ("bubblewrap", "socat", "ripgrep")
USER_NAMESPACES_COMMANDS = (
    "sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0",
    "unshare --user --map-root-user true",
)
# The actions the macOS proof job may use: no setup action for a language or tool runtime.
MACOS_JOB_ACTIONS = {"actions/checkout", "astral-sh/setup-uv"}
# The interpreter of the macOS proof job: the lowest supported version, from the output of the `python-versions` job.
MACOS_JOB_PYTHON = "${{ needs.python-versions.outputs.lowest }}"
MACOS_JOB_SYNC = f'uv sync --locked --all-extras --python "{MACOS_JOB_PYTHON}"'

# Section 4.5 item 9: every ci.yml job except the duplicate-file guard installs uv with setup-uv.
SETUP_UV_JOBS = tuple(job_id for job_id in CI_JOB_NAMES if job_id != "lint-no-duplicates")

# Section 5.4: the required contexts that do not depend on the declared Python versions.
STATIC_REQUIRED_CONTEXTS = (
    "Lint (ruff)",
    "Lint (bandit)",
    "Lint (no duplicates)",
    "Format check",
    "Type check (mypy)",
    "Analyze (python)",
    "Workflow lint",
    "Release tools tests",
    "Secret scan (gitleaks)",
    "Lockfile up to date",
    "PR title",
)

# Section 4.5 and 14.3: the Makefile targets PR A adds, and Section 4.4 and 14.3: the two PR C adds (`.PHONY` gains
# every name).
NEW_MAKE_TARGETS = (
    "print-gitleaks-version",
    "print-python-versions",
    "print-lowest-python",
    "lock-check",
    "check-title",
    "lint-workflows",
    "test-release-tools",
    "release-dry-run",
    "release-version",
)

# Section 14.3: the `## target: description` help lines (test-release-tools is checked separately).
HELP_DESCRIPTIONS = {
    "check-title": 'Validate a PR title against the conventional-commit rule (TITLE="feat: subject")',
    "lint-workflows": "Lint GitHub workflows with actionlint and yamllint (pinned, run through uvx)",
    "print-gitleaks-version": "Print the pinned gitleaks version (read by the CI secret-scan job)",
    "lock-check": "Fail if uv.lock is out of date with pyproject.toml (uv lock --check)",
    "print-python-versions": (
        "Print the supported Python versions declared in pyproject.toml as a JSON list (read by CI)"
    ),
    "print-lowest-python": "Print the lowest supported Python version (the one that runs the coverage gate)",
    "release-dry-run": "Show the release python-semantic-release would make next; changes nothing",
    "release-version": (
        "CI only. Bump version files, write the changelog, commit and tag locally (the release workflow pushes)"
    ),
}

# Section 14.3 and 4.5: the four release tool modules, in the order the spec names them. `test-release-tools` names
# them in this order in its help line, its test files and its --cov flags (AC-41).
RELEASE_TOOL_MODULES = ("conventional_title", "release_ops", "read_constant", "python_versions")
TEST_RELEASE_TOOLS_HELP = (
    "Release tooling tests with 100% line and branch coverage of tools/conventional_title.py, "
    "tools/release_ops.py, tools/read_constant.py and tools/python_versions.py"
)

# Section 4.5 "Make targets (normative)": the recipe of each new target, without a leading `@`.
MAKE_RECIPES = {
    "print-gitleaks-version": ("uv run --locked --quiet python tools/read_constant.py GITLEAKS_VERSION",),
    "print-python-versions": ("uv run --locked --quiet python tools/python_versions.py --format json",),
    "print-lowest-python": ("uv run --locked --quiet python tools/python_versions.py --format lowest",),
    "lock-check": ("uv lock --check",),
    # The recipe reads the title from the environment, never from a shell string such as the
    # `--title="$(TITLE)"` of Section 4.5, where a backtick or a double quote in a title would run as
    # code. make also expands command-line variables when it exports them, so the Makefile unexports
    # TITLE and exports its raw text (`$(value TITLE)`) as CHECK_TITLE, which the validator reads.
    "check-title": ("python3 tools/conventional_title.py --title-env CHECK_TITLE",),
    "lint-workflows": (
        "uvx --exclude-newer $(UVX_EXCLUDE_NEWER) --from actionlint-py==$(ACTIONLINT_PY_VERSION) actionlint",
        "uvx --exclude-newer $(UVX_EXCLUDE_NEWER) yamllint==$(YAMLLINT_VERSION) -s -c .github/yamllint.yml .github",
    ),
    # Section 4.4 "Make targets (normative)".
    "release-dry-run": ("$(PSR) -v --noop version --no-push --no-vcs-release",),
    "release-version": ("$(PSR) -v version --no-push --no-vcs-release",),
}

# Section 4.5 and D35: the full prerequisite list of `validate`.
VALIDATE_PREREQUISITES = (
    "lint-ruff",
    "lint-bandit",
    "lint-no-duplicates",
    "format-check",
    "typecheck",
    "test-coverage",
    "lint-workflows",
    "test-release-tools",
)

# Section 4.5 item 7 and Section 6.4 notes: actions that share one SHA repository-wide (AC-61).
SINGLE_PIN_ACTIONS = ("actions/checkout", "astral-sh/setup-uv")

# Section 4.8: the gitleaks hook repository and the hooks that stay in the pre-commit config.
GITLEAKS_REPO_URL = "https://github.com/gitleaks/gitleaks"
EXISTING_LOCAL_HOOKS = {
    "ruff-check": "uv run ruff check .",
    "ruff-format": "uv run ruff format --check .",
    "pre-push-validate": "make pre-push-check",
}

# Section 5.7: the yamllint config, verbatim.
YAMLLINT_CONFIG = {
    "extends": "default",
    "rules": {
        "document-start": "disable",
        "truthy": {"check-keys": False},
        "line-length": {"max": 160, "allow-non-breakable-words": True},
        "comments": {"min-spaces-from-content": 1},
    },
}

# Section 5.1: the commit parser options PR A adds.
COMMIT_PARSER_OPTIONS = {
    "allowed_tags": ["build", "chore", "ci", "docs", "feat", "fix", "perf", "refactor", "revert", "style", "test"],
    "minor_tags": ["feat"],
    "patch_tags": ["fix", "perf", "revert"],
    "parse_squash_commits": False,
    "ignore_merge_commits": True,
}

# Section 4.3 and 6.4: the token step's inputs are exactly these (actionlint does not check them), and the
# actions the workflow uses, by commit SHA and release comment. Never move a pin without the spec.
APP_TOKEN_INPUTS = {
    "client-id": "${{ vars.RELEASE_APP_CLIENT_ID }}",
    "private-key": "${{ secrets.RELEASE_APP_PRIVATE_KEY }}",
    "permission-contents": "write",
    "permission-pull-requests": "write",
    "permission-workflows": "write",
    "permission-checks": "read",
}
MERGE_WORKFLOW_PINS = {
    "actions/create-github-app-token": ("acaece7d8da19e4b5d04e168913c70a76932682e", "v3.5.0"),
    "actions/checkout": ("3d3c42e5aac5ba805825da76410c181273ba90b1", "v7.0.1"),
}
MERGE_STEP_ENV = {
    "GH_TOKEN": "${{ steps.app.outputs.token }}",
    "PR_NUMBER": "${{ inputs.pr }}",
    "DRY_RUN": "${{ inputs.dry_run && '1' || '' }}",
    "RUN_URL": "${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}",
}
MERGE_STEP_SCRIPT = (
    'args=(merge --repo "$GITHUB_REPOSITORY" --pr "$PR_NUMBER" --run-url "$RUN_URL") '
    'if [ -n "$DRY_RUN" ]; then args+=(--dry-run); fi python3 tools/release_ops.py "${args[@]}"'
)
# Section 4.6: .github/dependabot.yml and .github/CODEOWNERS (D56, D59).
DEPENDABOT_CONFIG = {
    "version": 2,
    "updates": [
        {
            "package-ecosystem": "github-actions",
            "directory": "/",
            "schedule": {"interval": "weekly"},
            "commit-message": {"prefix": "ci", "include": "scope"},
            "groups": {"github-actions": {"patterns": ["*"]}},
        }
    ],
}
# AC-65: titles Dependabot would give its pull requests (`ci(deps)` is the prefix plus the scope it includes).
DEPENDABOT_TITLES = (
    "ci(deps): bump the github-actions group with 3 updates",
    "ci(deps): bump actions/checkout from 7.0.1 to 7.1.0",
)
CODEOWNERS_LINES = [
    "# Global code owners for devbench.",
    "# Owners are requested for review. Merges into main run only through the merge-to-main workflow; "
    "see docs/releasing.md.",
    "# Documented at: https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/"
    "customizing-your-repository/about-code-owners",
    "* @matthew-dresden",
]
UNTRUSTED_EXPRESSION = re.compile(r"\$\{\{[^}]*\b(?:inputs|github\.event)\b")

# Section 9.3 Manifest (PR A) and AC-45: files added and modified by PR A.
PR_A_ADDED_FILES = (
    "tools/conventional_title.py",
    "tests/unit/test_conventional_title.py",
    "tools/read_constant.py",
    "tests/unit/test_read_constant.py",
    "tools/python_versions.py",
    "tests/unit/test_python_versions.py",
    "tests/unit/test_release_workflows.py",
    ".github/workflows/pr-title.yml",
    ".github/yamllint.yml",
    "docs/releasing.md",
    "docs/secret-scanning.md",
)
PR_A_MODIFIED_FILES = (
    ".github/workflows/ci.yml",
    ".github/workflows/codeql-analysis.yml",
    ".pre-commit-config.yaml",
    "Makefile",
    "pyproject.toml",
    "src/devbench/constants.py",
    "README.md",
)
# Section 9.3 Manifest (PR B) and AC-45: files added and modified by PR B (tools/conventional_title.py gains the
# public escape helper, and its docstring stops describing the merge gate as planned).
PR_B_ADDED_FILES = (
    "tools/release_ops.py",
    "tests/unit/test_release_ops.py",
    ".github/workflows/merge-to-main.yml",
    ".github/dependabot.yml",
)
PR_B_MODIFIED_FILES = (
    ".github/CODEOWNERS",
    "tests/unit/test_release_workflows.py",
    "Makefile",
    "docs/releasing.md",
    "tools/conventional_title.py",
)
# Section 9.3 Manifest (PR C) and AC-45: the file PR C adds and the files it modifies (tools/release_ops.py and
# tests/unit/test_release_ops.py were added by PR B, so they stay in the added list and are not repeated here).
PR_C_ADDED_FILES = (".github/workflows/release.yml",)
PR_C_MODIFIED_FILES = ("pyproject.toml", "CHANGELOG.md", "Makefile", "docs/releasing.md", "README.md")
# Section 1.5 and 5.1 (PR D, D28): the plugin manifests a release stamps with its version, and how many `version`
# fields each holds. A marketplace file carries two (`metadata` and `plugins[0]`), a plugin.json one. PSR's pattern
# rewrites every one of them (Section 1.9), so all six equal the release version.
PLUGIN_VERSION_FIELD_COUNTS = {
    "plugin/.claude-plugin/marketplace.json": 2,
    "plugin/devbench-orchestrate/.claude-plugin/plugin.json": 1,
    "plugin-authoring/.claude-plugin/marketplace.json": 2,
    "plugin-authoring/devbench-authoring/.claude-plugin/plugin.json": 1,
}
# Section 5.1: the `version_variables` list, in the order the spec gives it.
PLUGIN_VERSION_VARIABLES = [f"{path}:version" for path in PLUGIN_VERSION_FIELD_COUNTS]
# Section 9.3 Manifest (PR D) and AC-45: the manifests PR D modifies (its other files are in the lists above).
PR_D_MODIFIED_FILES = tuple(PLUGIN_VERSION_FIELD_COUNTS)
# AC-45: lines holding U+2014 that already existed in a modified file and stay untouched.
PRE_EXISTING_EM_DASH_LINES = {"pyproject.toml": 15, "CHANGELOG.md": 2}

# Section 9.4: the 40 paths PR R deleted (AC-75).
DELETED_PATHS = (
    "infra/README.md",
    "infra/ansible/.ansible-lint",
    "infra/ansible/.yamllint",
    "infra/ansible/ansible.cfg",
    "infra/ansible/inventory.aws_ec2.yml",
    "infra/ansible/playbooks/bootstrap.yml",
    "infra/ansible/playbooks/refresh.yml",
    "infra/ansible/roles/base/tasks/main.yml",
    "infra/ansible/roles/claude-cli/tasks/main.yml",
    "infra/ansible/roles/devbench-sessions/tasks/main.yml",
    "infra/ansible/roles/docker/tasks/main.yml",
    "infra/ansible/roles/git-auth/tasks/main.yml",
    "infra/ansible/roles/infra-tools/tasks/main.yml",
    "infra/ansible/roles/examplepm-cli/tasks/main.yml",
    "infra/ansible/roles/languages/tasks/main.yml",
    "infra/ansible/roles/workspace/tasks/main.yml",
    "infra/docs/architecture.md",
    "infra/docs/operator-runbook.md",
    "infra/ssh/config.template",
    "infra/terraform/modules/ec2-dev-instance/main.tf",
    "infra/terraform/modules/ec2-dev-instance/outputs.tf",
    "infra/terraform/modules/ec2-dev-instance/user_data.sh.tpl",
    "infra/terraform/modules/ec2-dev-instance/variables.tf",
    "infra/terraform/modules/network/main.tf",
    "infra/terraform/modules/network/outputs.tf",
    "infra/terraform/modules/network/variables.tf",
    "infra/terraform/modules/state-bucket/main.tf",
    "infra/terraform/modules/state-bucket/outputs.tf",
    "infra/terraform/modules/state-bucket/variables.tf",
    "infra/terragrunt/_env/account.hcl",
    "infra/terragrunt/_env/common.hcl",
    "infra/terragrunt/instances/.gitkeep",
    "infra/terragrunt/instances/_template/terragrunt.hcl",
    "infra/terragrunt/network/terragrunt.hcl",
    "infra/terragrunt/root.hcl",
    ".github/workflows/infra-validate.yml",
    "tools/devbench_session.py",
    "tests/unit/test_devbench_session.py",
    "docs/remote-ec2-setup.md",
    "docs/infrastructure.md",
)
DELETED_DOCS = ("docs/remote-ec2-setup.md", "docs/infrastructure.md")

# Section 9.4: the `.gitignore` lines PR R removed (AC-77).
REMOVED_GITIGNORE_LINES = (
    "infra/terragrunt/instances/*",
    "!infra/terragrunt/instances/_template/",
    "!infra/terragrunt/instances/.gitkeep",
    "**/.terraform/",
    "**/.terragrunt-cache/",
    "**/terraform.tfstate",
    "**/terraform.tfstate.backup",
    "**/.terraform.lock.hcl",
    "**/crash.log",
    "**/crash.*.log",
    "infra/terragrunt/**/backend.tf",
    "infra/terragrunt/**/provider.tf",
    "infra/terragrunt/**/ami_lookup.tf",
)

# Section 8: README rows and docs content PR A owns.
README_RELEASING_ROW = "**Merging to main or cutting a release**"
README_SECRETS_ROW = "**Secrets and secret scanning**"

# D17 (Approach step 17b): wherever the docs list prerequisites, they say uv must be exactly the pinned version.
TOOLCHAIN_PINS_DOC = "docs/releasing.md"
TOOLCHAIN_PINS_HEADING = "Toolchain pins"
UV_PREREQUISITE_PLACES = (("README.md", "Try it now"), ("docs/zero-to-ready.md", "Prerequisites"))
README_SECTIONS_THAT_RUN_UV = ("CLI reference", "Make targets")
DEVCONTAINER_HEADING = "Pin uv in a VS Code devcontainer"
DEVCONTAINER_RECIPES = {
    "dockerfile-copy": "COPY --from=ghcr.io/astral-sh/uv:<X.Y.Z> /uv /uvx /bin/",
    "dockerfile-property": "`build.dockerfile`",
    "installer-in-post-create": '"postCreateCommand": "curl -LsSf https://astral.sh/uv/<X.Y.Z>/install.sh | sh"',
}
# D17 as amended after Gate 1 round 9: the docs say which uv commands the pin stops and what a uv bump edits.
UV_PIN_REFUSAL = "`uv run`, `uv sync` and `uv lock` refuse to run in this repository"
UV_PIN_OVERSTATEMENTS = {
    "every-make-target": re.compile(r"every `make` target", re.IGNORECASE),
    "every-target-that-calls-uv": re.compile(r"every target that calls uv", re.IGNORECASE),
}
UV_BUMP_TITLE = "build: bump uv to"
UV_BUMP_CLAIMED_ONE_LINE = "changes only that line"

# Compiled patterns
USES_LINE = re.compile(r"^\s*(?:-\s+)?uses:\s*(?P<spec>\S+)(?:\s+#\s*(?P<comment>.*?))?\s*$")
PINNED_SPEC = re.compile(r"^(?P<repo>[\w.-]+/[\w.-]+)(?P<subpath>(?:/[\w.-]+)*)@(?P<sha>[0-9a-f]{40})$")
VERSION_COMMENT = re.compile(r"^v\d+\.\d+\.\d+$")
PYTHON_VERSION_LITERAL = re.compile(r"(?<![\w.])3\.\d{1,2}(?!\d)")
SEMVER = re.compile(r"\d+\.\d+\.\d+")
PYTHON_CLASSIFIER = re.compile(r"^Programming Language :: Python :: 3\.(?P<minor>\d+)$")
UV_INSTALL_ELSEWHERE = re.compile(
    r"pip3?\s+install[^\n]*\buv\b|pipx\s+install[^\n]*\buv\b|astral\.sh/uv|brew\s+install\s+uv|cargo\s+install[^\n]*\buv\b",
    re.IGNORECASE,
)
MAKE_TARGET_INVOCATION = re.compile(r"\bmake\s+(?:-\S+\s+)*(?P<target>[A-Za-z0-9_.-]+)")
CODE_FENCE = re.compile(r"^(?P<fence>`{3,}|~{3,}).*?^(?P=fence)", re.MULTILINE | re.DOTALL)
CODE_SPAN = re.compile(r"`[^`\n]*`")
INLINE_LINK = re.compile(r"!?\[[^\]\n]*\]\(\s*<?(?P<target>[^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
REFERENCE_DEFINITION = re.compile(r"^ {0,3}\[[^\]\n]+\]:\s*<?(?P<target>\S+?)>?(?:\s+\S.*)?$", re.MULTILINE)

# ---------------------------------------------------------------------------
# File access and parsing helpers
# ---------------------------------------------------------------------------


def _read_text(rel: str) -> str:
    path = REPO_ROOT / rel
    assert path.is_file(), f"{rel} is missing"
    return path.read_text(encoding="utf-8")


@functools.cache
def _load_yaml(rel: str) -> Any:
    return yaml.safe_load(_read_text(rel))


@functools.cache
def _pyproject() -> dict[str, Any]:
    return tomllib.loads(_read_text("pyproject.toml"))


def _workflow_names() -> list[str]:
    discovered = {path.name for pattern in ("*.yml", "*.yaml") for path in WORKFLOWS_DIR.glob(pattern)}
    return sorted(discovered | set(PR_A_WORKFLOWS) | set(PR_B_WORKFLOWS) | set(PR_C_WORKFLOWS))


WORKFLOW_NAMES = _workflow_names()


def _workflow(name: str) -> dict[Any, Any]:
    doc = _load_yaml(f".github/workflows/{name}")
    assert isinstance(doc, dict), f".github/workflows/{name} is not a YAML mapping"
    return doc


def _triggers(doc: dict[Any, Any]) -> dict[str, Any]:
    triggers = doc.get("on", doc.get(True))
    assert isinstance(triggers, dict), "the workflow has no `on` mapping"
    return triggers


def _normalized_trigger(config: Any) -> dict[str, Any]:
    """An event's settings with a bare event as ``{}`` and each ``types`` list sorted."""
    settings = config or {}
    assert isinstance(settings, dict), f"an event must be bare or a mapping, got {config!r}"
    return {key: sorted(value) if key == "types" else value for key, value in settings.items()}


def _jobs(doc: dict[Any, Any]) -> dict[str, dict[str, Any]]:
    jobs = doc.get("jobs")
    assert isinstance(jobs, dict) and jobs, "the workflow has no jobs"
    return jobs


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return list(job.get("steps") or [])


def _ci_job(job_id: str) -> dict[str, Any]:
    jobs = _jobs(_workflow("ci.yml"))
    assert job_id in jobs, f"ci.yml has no job `{job_id}`"
    return jobs[job_id]


def _runs(job: dict[str, Any]) -> list[str]:
    return [str(step["run"]) for step in _steps(job) if "run" in step]


def _all_runs(doc: dict[Any, Any]) -> list[str]:
    return [run for job in _jobs(doc).values() for run in _runs(job)]


def _steps_using(job: dict[str, Any], action: str) -> list[dict[str, Any]]:
    return [step for step in _steps(job) if str(step.get("uses", "")).startswith(f"{action}@")]


def _squash(text: str) -> str:
    return " ".join(str(text).split())


def _condition(text: Any) -> str:
    """Normalise an ``if:`` value, dropping an optional ``${{ }}`` wrapper and extra spaces."""
    return _squash(re.sub(r"^\s*\$\{\{\s*(.*?)\s*\}\}\s*$", r"\1", str(text)))


def _needs(job: dict[str, Any]) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else list(needs)


def _shell_segments(run: str) -> list[str]:
    """Split a ``run:`` script into command segments at newlines and shell separators."""
    return [segment.strip() for segment in re.split(r"\n|&&|\|\||;|\|", run) if segment.strip()]


def _commands(run_scripts: list[str], pattern: str) -> list[str]:
    compiled = re.compile(pattern)
    return [seg for run in run_scripts for seg in _shell_segments(run) if compiled.search(seg)]


def _github_glob_matches(pattern: str, ref: str) -> bool:
    """Evaluate a GitHub Actions branch filter pattern (``*`` stops at ``/``, ``**`` does not)."""
    regex = ""
    index = 0
    while index < len(pattern):
        if pattern.startswith("**", index):
            regex += ".*"
            index += 2
            continue
        char = pattern[index]
        if char == "*":
            regex += "[^/]*"
        elif char == "?":
            regex += "[^/]"
        else:
            regex += re.escape(char)
        index += 1
    return re.fullmatch(regex, ref) is not None


@dataclass(frozen=True)
class UsesLine:
    """One ``uses:`` line of a workflow with its trailing ``# <comment>``."""

    workflow: str
    number: int
    spec: str
    comment: str | None


def _uses_lines(workflow: str) -> list[UsesLine]:
    lines = _read_text(f".github/workflows/{workflow}").splitlines()
    found = []
    for number, line in enumerate(lines, start=1):
        match = USES_LINE.match(line)
        if match:
            found.append(UsesLine(workflow, number, match["spec"], match["comment"]))
    return found


def _parsed_uses(workflow: str) -> list[str]:
    refs: list[str] = []
    for job in _jobs(_workflow(workflow)).values():
        if "uses" in job:
            refs.append(str(job["uses"]))
        refs.extend(str(step["uses"]) for step in _steps(job) if "uses" in step)
    return refs


# Makefile helpers


def _makefile_text() -> str:
    return _read_text("Makefile")


def _make_variables(text: str) -> dict[str, str]:
    pattern = re.compile(r"^(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*[:?+]?=\s*(?P<value>.*?)\s*$", re.MULTILINE)
    return {match["name"]: match["value"] for match in pattern.finditer(text)}


def _expand(value: str, variables: dict[str, str]) -> str:
    for _ in range(10):
        expanded = re.sub(r"\$\((?P<name>[A-Za-z_][A-Za-z0-9_]*)\)", lambda m: variables.get(m["name"], m[0]), value)
        if expanded == value:
            return expanded
        value = expanded
    return value


def _recipe(text: str, target: str) -> list[str]:
    """Return the logical recipe lines of a target (backslash continuations joined).

    A target-specific assignment such as ``check-title: export NAME := value`` is not the rule.
    """
    lines = text.splitlines()
    assignment = r"\s*(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*\s*[:?+!]?="
    rule = re.compile(rf"{re.escape(target)}:(?!=)(?!{assignment})")
    start = next((index for index, line in enumerate(lines) if rule.match(line)), None)
    assert start is not None, f"the Makefile has no `{target}:` rule"
    logical: list[str] = []
    pending = ""
    for line in lines[start + 1 :]:
        if not line.startswith("\t"):
            break
        piece = (f"{pending} {line.strip()}" if pending else line.strip()).strip()
        if piece.endswith("\\"):
            pending = piece[:-1].rstrip()
            continue
        pending = ""
        logical.append(piece)
    if pending:
        logical.append(pending)
    return logical


def _strip_recipe_prefix(line: str) -> str:
    return line.lstrip("@-+ ")


def _prerequisites(text: str, target: str) -> list[str]:
    match = re.search(rf"^{re.escape(target)}:(?!=)[ \t]*(?P<deps>[^#\n]*)$", text, re.MULTILINE)
    assert match, f"the Makefile has no `{target}:` line"
    return match["deps"].split()


def _phony_targets(text: str) -> set[str]:
    return {name for line in re.findall(r"^\.PHONY:(.*)$", text, re.MULTILINE) for name in line.split()}


def _help_lines(text: str) -> dict[str, str]:
    pattern = re.compile(r"^## (?P<target>[A-Za-z0-9_.-]+): (?P<description>.+)$", re.MULTILINE)
    return {match["target"]: match["description"] for match in pattern.finditer(text)}


def _run_command(
    argv: list[str], *, cwd: Path = REPO_ROOT, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv, cwd=cwd, env=env, capture_output=True, text=True, check=False, timeout=SUBPROCESS_TIMEOUT_SECONDS
    )


def _clean_env() -> dict[str, str]:
    """A copy of the environment without runner-owned, stub, pre-commit and title variables.

    Dropping the ``GITHUB_*`` variables keeps a test run on a CI runner from appending to the
    real job summary or environment files, dropping the ``PRE_COMMIT*`` variables keeps the range
    of a running pre-push hook out of the probe repositories, and dropping ``TITLE`` makes the
    unset case real.
    """
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GITHUB_", "STUB_", "PRE_COMMIT")) and key != "TITLE"
    }


# The variables GNU make reads from its environment or sets for the recipes it runs, from the GNU
# make manual (https://www.gnu.org/software/make/manual/make.html): section 5.7.3 "Communicating
# Options to a Sub-make" (MAKEFLAGS, GNUMAKEFLAGS, MFLAGS, MAKEOVERRIDES), section 5.7.2
# "Communicating Variables to a Sub-make" (MAKELEVEL, MAKEFILES), section 3.4 "The Variable
# MAKEFILES", section 6.14 "Other Special Variables" (MAKE_TERMOUT, MAKE_TERMERR, MAKE_RESTARTS)
# and section 13.2 "Synchronized Terminal Output" (MAKE_TERMOUT, MAKE_TERMERR). Of these the
# `man make` of GNU Make 3.81 (macOS) names only MAKEFLAGS; the rest come from the manual of 4.x.
MAKE_OWNED_VARIABLES = (
    "MAKEFLAGS",
    "GNUMAKEFLAGS",
    "MFLAGS",
    "MAKEOVERRIDES",
    "MAKELEVEL",
    "MAKEFILES",
    "MAKE_TERMOUT",
    "MAKE_TERMERR",
    "MAKE_RESTARTS",
)


def _make_env() -> dict[str, str]:
    """``_clean_env()`` without ``MAKE_OWNED_VARIABLES``, so a make answers the same inside a recipe.

    Run by a recipe (``make test-unit`` runs pytest), this process inherits ``MAKELEVEL`` and
    ``MAKEFLAGS``, which turn a make started from here into a sub-make that prints directory lines.
    """
    return {key: value for key, value in _clean_env().items() if key not in MAKE_OWNED_VARIABLES}


def _make(*args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run ``make --no-print-directory <args>`` from the repository root; the one way these tests start make.

    The environment is ``_make_env()`` plus ``extra_env``. ``--no-print-directory`` keeps the
    ``Entering directory`` and ``Leaving directory`` lines out of stdout on any make version.
    """
    return _run_command(["make", "--no-print-directory", *args], env={**_make_env(), **(extra_env or {})})


# constants.py, pyproject and pre-commit helpers


def _string_constant(rel: str, name: str) -> str:
    """Read a top-level annotated ``NAME: str = "..."`` constant with ``ast`` (never imported)."""
    tree = ast.parse(_read_text(rel))
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
            assert isinstance(node.annotation, ast.Name) and node.annotation.id == "str", f"{name} is not `: str`"
            assert isinstance(node.value, ast.Constant) and isinstance(node.value.value, str), (
                f"{name} is not a literal"
            )
            return node.value.value
    raise AssertionError(f"{name} is not defined in {rel}")


def _minors_from_pyproject(pyproject: dict[str, Any]) -> list[int]:
    """The sorted ``3.N`` minors declared by the classifiers of a parsed ``pyproject.toml``."""
    classifiers = pyproject["project"]["classifiers"]
    minors = sorted(int(match["minor"]) for text in classifiers if (match := PYTHON_CLASSIFIER.match(text)))
    assert minors, "pyproject.toml declares no `Programming Language :: Python :: 3.N` classifiers (AC-71)"
    return minors


def _declared_minors() -> list[int]:
    return _minors_from_pyproject(_pyproject())


def _versions_from_pyproject(pyproject: dict[str, Any]) -> list[str]:
    return [f"3.{minor}" for minor in _minors_from_pyproject(pyproject)]


def _declared_versions() -> list[str]:
    return _versions_from_pyproject(_pyproject())


def _required_contexts(versions: list[str]) -> list[str]:
    """Section 5.4: the static contexts plus one ``Tests (Python X.Y)`` per declared version."""
    return [*STATIC_REQUIRED_CONTEXTS, *(f"Tests (Python {version})" for version in versions)]


def _gitleaks_repo() -> dict[str, Any]:
    config = _load_yaml(".pre-commit-config.yaml")
    repos = [repo for repo in config["repos"] if repo.get("repo") == GITLEAKS_REPO_URL]
    assert len(repos) == 1, f".pre-commit-config.yaml must hold exactly one {GITLEAKS_REPO_URL} repo block"
    return repos[0]


def _gitleaks_push_hook() -> dict[str, Any]:
    hooks = [hook for hook in _gitleaks_repo()["hooks"] if hook.get("alias") == "gitleaks-push"]
    assert len(hooks) == 1, "the gitleaks repo block must hold exactly one hook with alias gitleaks-push"
    return hooks[0]


# Markdown helpers


def _markdown_files() -> list[Path]:
    result = _run_command(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "*.md"])
    assert result.returncode == 0, result.stderr
    paths = [REPO_ROOT / name for name in result.stdout.split("\0") if name]
    return sorted(path for path in paths if path.is_file())


def _local_link_targets(markdown: Path) -> list[str]:
    """Repo-relative targets of every local Markdown link (inline and reference style)."""
    text = CODE_SPAN.sub("", CODE_FENCE.sub("", markdown.read_text(encoding="utf-8")))
    raw_targets = [m["target"] for m in INLINE_LINK.finditer(text)]
    raw_targets += [m["target"] for m in REFERENCE_DEFINITION.finditer(text)]
    resolved: list[str] = []
    for raw in raw_targets:
        parts = urlsplit(raw)
        if parts.scheme or parts.netloc or not parts.path:
            continue
        target = (markdown.parent / unquote(parts.path)).resolve()
        if target.is_relative_to(REPO_ROOT):
            resolved.append(target.relative_to(REPO_ROOT).as_posix())
    return resolved


def _heading_section(text: str, title: str) -> str:
    """Return the body of the Markdown section titled ``title`` (any heading level, fences skipped)."""
    lines = text.splitlines()
    level = 0
    body: list[str] = []
    in_fence = False
    for line in lines:
        if line.startswith(("```", "~~~")):
            in_fence = not in_fence
        heading = None if in_fence else re.match(r"^(?P<hashes>#{1,6})\s+(?P<title>.*?)\s*$", line)
        if heading and level and len(heading["hashes"]) <= level:
            return "\n".join(body)
        if heading and not level and heading["title"] == title:
            level = len(heading["hashes"])
            continue
        if level:
            body.append(line)
    assert level, f"no `{title}` heading"
    return "\n".join(body)


def _slug(title: str) -> str:
    """GitHub's anchor for a heading title: lowercase, punctuation dropped, spaces to hyphens."""
    return re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-")


def _heading_anchors(text: str) -> set[str]:
    """The anchor of every Markdown heading in ``text`` (fences skipped; no duplicate-title suffixes)."""
    anchors: set[str] = set()
    in_fence = False
    for line in text.splitlines():
        if line.startswith(("```", "~~~")):
            in_fence = not in_fence
        heading = None if in_fence else re.match(r"^#{1,6}\s+(?P<title>.*?)\s*$", line)
        if heading:
            anchors.add(_slug(heading["title"]))
    return anchors


def _local_links(doc: str, text: str) -> list[tuple[str, str]]:
    """``(repo-relative path, anchor)`` of every local inline link in ``text``, a part of the file ``doc``.

    A link with no path (``#anchor``) points into ``doc`` itself. External links are skipped.
    """
    stripped = CODE_SPAN.sub("", CODE_FENCE.sub("", text))
    links: list[tuple[str, str]] = []
    for match in INLINE_LINK.finditer(stripped):
        parts = urlsplit(match["target"])
        if parts.scheme or parts.netloc:
            continue
        target = (REPO_ROOT / doc).parent / unquote(parts.path) if parts.path else REPO_ROOT / doc
        links.append((target.resolve().relative_to(REPO_ROOT).as_posix(), unquote(parts.fragment)))
    return links


def _pinned_uv_version() -> str:
    """The ``X.Y.Z`` of ``[tool.uv] required-version = "==X.Y.Z"``, the one place the uv pin lives (AC-60, D54)."""
    required = _pyproject().get("tool", {}).get("uv", {}).get("required-version")
    assert required, "pyproject.toml has no [tool.uv] required-version (AC-60, D54)"
    match = re.fullmatch(r"==(?P<version>\d+\.\d+\.\d+)", required)
    assert match, f"[tool.uv] required-version must be ==X.Y.Z, got {required!r}"
    return match["version"]


def _doc_section(doc: str, *headings: str) -> str:
    """The body of the section reached by following ``headings`` (outermost first) in the Markdown file ``doc``."""
    body = _read_text(doc)
    for heading in headings:
        body = _heading_section(body, heading)
    return body


def _uv_pin_comment() -> str:
    """The comment lines directly above ``required-version`` in ``pyproject.toml``, joined on single spaces."""
    lines = _read_text("pyproject.toml").splitlines()
    pin_lines = [index for index, line in enumerate(lines) if line.startswith("required-version")]
    assert len(pin_lines) == 1, f"pyproject.toml needs exactly one `required-version` line, found {len(pin_lines)}"
    comment: list[str] = []
    for line in reversed(lines[: pin_lines[0]]):
        if not line.startswith("#"):
            break
        comment.insert(0, line.removeprefix("#").strip())
    assert comment, "pyproject.toml has no comment directly above `required-version`"
    return " ".join(comment)


def _uv_bump_paragraph() -> str:
    """The one paragraph of ``docs/releasing.md`` (`Toolchain pins`, `uv`) that describes a uv bump."""
    section = _doc_section(TOOLCHAIN_PINS_DOC, TOOLCHAIN_PINS_HEADING, "uv")
    paragraphs = [paragraph for paragraph in section.split("\n\n") if UV_BUMP_TITLE in paragraph]
    assert len(paragraphs) == 1, (
        f"{TOOLCHAIN_PINS_DOC} `uv` needs one paragraph that describes `{UV_BUMP_TITLE}`, found {len(paragraphs)}"
    )
    return paragraphs[0]


# Where the docs and the pin's own comment say what the uv pin does, each read as the text that holds the statement.
UV_PIN_STATEMENTS: dict[str, Callable[[], str]] = {
    "README.md": functools.partial(_doc_section, "README.md", "Try it now"),
    TOOLCHAIN_PINS_DOC: functools.partial(_doc_section, TOOLCHAIN_PINS_DOC, TOOLCHAIN_PINS_HEADING, "uv"),
    "pyproject.toml": _uv_pin_comment,
}
# The whole text of each place, because an overstatement can sit anywhere in a doc, not only beside the pin.
UV_PIN_WHOLE_TEXTS: dict[str, Callable[[], str]] = {
    "README.md": functools.partial(_read_text, "README.md"),
    TOOLCHAIN_PINS_DOC: functools.partial(_read_text, TOOLCHAIN_PINS_DOC),
    "pyproject.toml": _uv_pin_comment,
}


def _assert_links_to_heading(doc: str, text: str, target: str, heading: str) -> None:
    """``text`` (a part of ``doc``) links ``target`` at the anchor of ``heading``, and ``target`` has that heading."""
    anchor = _slug(heading)
    assert (target, anchor) in _local_links(doc, text), f"{doc} must link {target}#{anchor} (the `{heading}` heading)"
    assert anchor in _heading_anchors(_read_text(target)), f"{target} has no `{heading}` heading to link (#{anchor})"


# ===========================================================================
# AC-9, AC-11: .github/workflows/pr-title.yml (Section 4.2)
# ===========================================================================


def test_pr_title_workflow_exists() -> None:
    assert (WORKFLOWS_DIR / "pr-title.yml").is_file(), ".github/workflows/pr-title.yml is missing (AC-9, spec 4.2)"


def test_pr_title_triggers_only_on_pull_request_to_main_with_four_types() -> None:
    triggers = _triggers(_workflow("pr-title.yml"))
    assert set(triggers) == {"pull_request"}, f"pr-title.yml triggers must be only pull_request, got {set(triggers)}"
    pull_request = triggers["pull_request"] or {}
    assert set(pull_request) == {"branches", "types"}, f"unexpected pull_request keys {set(pull_request)}"
    assert pull_request["branches"] == ["main"]
    assert sorted(pull_request["types"]) == ["edited", "opened", "reopened", "synchronize"]
    assert len(pull_request["types"]) == 4


@pytest.mark.parametrize(
    ("base", "expected"),
    [
        ("main", True),
        ("epic/0-ci-smoke", False),
        ("epic/E2-release/nested", False),
        ("release/1.0", False),
        ("mainline", False),
        ("feature/main", False),
    ],
)
def test_pr_title_workflow_runs_for_base_main_only(base: str, expected: bool) -> None:
    # AC-11 (static half): the branches filter excludes epic/* and every other base.
    patterns = _triggers(_workflow("pr-title.yml"))["pull_request"]["branches"]
    assert any(_github_glob_matches(pattern, base) for pattern in patterns) is expected


def test_pr_title_workflow_and_job_are_named_pr_title_with_read_only_permissions() -> None:
    doc = _workflow("pr-title.yml")
    assert doc["name"] == "PR title"
    jobs = _jobs(doc)
    assert [job.get("name") for job in jobs.values()] == ["PR title"], "exactly one job, named `PR title` (AC-9)"
    assert doc["permissions"] == {"contents": "read"}
    for job_id, job in jobs.items():
        assert "write" not in (job.get("permissions") or {}).values(), f"job {job_id} widens permissions"


def test_pr_title_reaches_the_script_only_through_env() -> None:
    # AC-9 and D41: the title is passed as env PR_TITLE and read with --title-env.
    doc = _workflow("pr-title.yml")
    validators = [
        step
        for job in _jobs(doc).values()
        for step in _steps(job)
        if "conventional_title.py" in str(step.get("run", ""))
    ]
    assert len(validators) == 1, "exactly one step runs tools/conventional_title.py"
    step = validators[0]
    assert {key: _squash(value) for key, value in step["env"].items()} == {
        "PR_TITLE": "${{ github.event.pull_request.title }}"
    }
    assert _squash(step["run"]) == "python3 tools/conventional_title.py --title-env PR_TITLE"
    assert not re.search(r"--title(?!-env)", step["run"]), "the title must not be passed with --title"
    code_lines = [
        line for line in _read_text(".github/workflows/pr-title.yml").splitlines() if not line.lstrip().startswith("#")
    ]
    assert sum(line.count("github.event.pull_request.title") for line in code_lines) == 1


@pytest.mark.parametrize("workflow", WORKFLOW_NAMES)
def test_no_run_script_interpolates_the_pull_request_title(workflow: str) -> None:
    offenders = [run for run in _all_runs(_workflow(workflow)) if "github.event.pull_request.title" in run]
    assert not offenders, f"{workflow}: run scripts interpolate the PR title (AC-9, D41): {offenders}"


def test_pr_title_workflow_matches_the_normative_content_of_section_4_2() -> None:
    doc = _workflow("pr-title.yml")
    assert doc["concurrency"] == {
        "group": "pr-title-${{ github.event.pull_request.number }}",
        "cancel-in-progress": True,
    }
    job = next(iter(_jobs(doc).values()))
    assert job["runs-on"] == "ubuntu-24.04"
    assert job["timeout-minutes"] == 5
    steps = _steps(job)
    assert len(steps) == 2
    assert str(steps[0].get("uses", "")).startswith("actions/checkout@")
    assert steps[1].get("name") == "Validate the PR title"
    assert steps[1].get("shell") == "bash"


# ===========================================================================
# AC-39, AC-72: .github/workflows/ci.yml jobs, triggers and concurrency (Section 4.5)
# ===========================================================================


def test_ci_pull_request_trigger_has_no_branch_filter_and_keeps_its_types() -> None:
    pull_request = _triggers(_workflow("ci.yml")).get("pull_request") or {}
    assert set(pull_request) == {"types"}, f"pull_request must carry only `types`, got {set(pull_request)}"
    assert sorted(pull_request["types"]) == ["opened", "reopened", "synchronize"]


def test_ci_push_trigger_is_main_only() -> None:
    assert _triggers(_workflow("ci.yml")).get("push") == {"branches": ["main"]}


@pytest.mark.parametrize("workflow", list(EXPECTED_TRIGGERS))
def test_workflow_triggers_are_exactly_the_ones_the_spec_states(workflow: str) -> None:
    # Dropping an event (for example the manual dispatch), adding one, or filtering a branch or an
    # event type changes which pull requests and pushes run these workflows, so the whole mapping is
    # pinned.
    triggers = _triggers(_workflow(workflow))
    expected = EXPECTED_TRIGGERS[workflow]
    missing = sorted(set(expected) - set(triggers))
    unexpected = sorted(set(triggers) - set(expected))
    assert not missing and not unexpected, f"{workflow}: `on:` lacks {missing} and has unexpected {unexpected}"
    for event, settings in expected.items():
        actual = _normalized_trigger(triggers[event])
        assert actual == settings, f"{workflow}: `{event}` settings are {actual}, the spec states {settings}"


def test_ci_cancel_in_progress_is_true_only_for_pull_requests() -> None:
    concurrency = _workflow("ci.yml")["concurrency"]
    assert _condition(concurrency["cancel-in-progress"]) == "github.event_name == 'pull_request'"


def test_ci_workflow_permissions_stay_read_only() -> None:
    assert _workflow("ci.yml")["permissions"] == {"contents": "read"}


@pytest.mark.parametrize("job_id", list(CI_JOB_NAMES))
def test_no_ci_job_holds_a_write_permission(job_id: str) -> None:
    """A job that declares no permissions has the workflow's read-only ones; a job that declares some may not widen."""
    permissions = _ci_job(job_id).get("permissions") or {}
    values = list(permissions.values()) if isinstance(permissions, dict) else [permissions]
    assert not [value for value in values if "write" in str(value)], f"job {job_id} holds {permissions}"


def test_the_tests_job_runs_on_the_hosted_ubuntu_label() -> None:
    """The job that holds the sandbox proof runs on a runner GitHub hosts: no self-hosted label, no expression."""
    runs_on = _ci_job("tests")["runs-on"]
    assert runs_on == "ubuntu-24.04"
    assert "self-hosted" not in str(runs_on)
    assert "${{" not in str(runs_on)


@pytest.mark.parametrize(("job_id", "name"), list(CI_JOB_NAMES.items()))
def test_ci_declares_job_with_its_check_name(job_id: str, name: str) -> None:
    assert _ci_job(job_id).get("name") == name


def test_ci_declares_exactly_the_spec_jobs() -> None:
    assert set(_jobs(_workflow("ci.yml"))) == set(CI_JOB_NAMES)


def test_ci_has_no_test_coverage_job() -> None:
    jobs = _jobs(_workflow("ci.yml"))
    assert "test-coverage" not in jobs, "job `test-coverage` must be replaced by python-versions and tests (AC-72)"
    assert "Tests + coverage (>=98%)" not in [job.get("name") for job in jobs.values()]


@pytest.mark.parametrize(("job_id", "targets"), list(CI_JOB_MAKE_TARGETS.items()))
def test_ci_job_runs_its_make_targets(job_id: str, targets: tuple[str, ...]) -> None:
    invoked = {m["target"] for run in _runs(_ci_job(job_id)) for m in MAKE_TARGET_INVOCATION.finditer(run)}
    assert invoked == set(targets), f"ci.yml job {job_id} runs make targets {invoked}, expected {set(targets)}"


@pytest.mark.parametrize("workflow", WORKFLOW_NAMES)
def test_no_job_or_step_condition_mentions_draft(workflow: str) -> None:
    # AC-39, AC-51 and Section 3.2: a draft guard would report nothing on a draft PR.
    doc = _workflow(workflow)
    conditions = []
    for job_id, job in _jobs(doc).items():
        conditions.append((job_id, job.get("if")))
        conditions.extend((f"{job_id}/{step.get('name', step.get('id', '?'))}", step.get("if")) for step in _steps(job))
    offenders = [
        where for where, condition in conditions if condition is not None and "draft" in str(condition).lower()
    ]
    assert not offenders, f"{workflow}: draft guards at {offenders}"


def test_every_validate_prerequisite_is_run_by_some_ci_job() -> None:
    # AC-42: `make validate` stays identical to CI.
    ci_targets = {m["target"] for run in _all_runs(_workflow("ci.yml")) for m in MAKE_TARGET_INVOCATION.finditer(run)}
    prerequisites = _prerequisites(_makefile_text(), "validate")
    missing = [target for target in prerequisites if target not in ci_targets]
    assert not missing, f"validate prerequisites not run by any ci.yml job: {missing}"


# AC-72: the python-versions and tests jobs


def test_python_versions_job_publishes_the_declared_versions() -> None:
    job = _ci_job("python-versions")
    assert job.get("outputs") == {"all": "${{ steps.v.outputs.all }}", "lowest": "${{ steps.v.outputs.lowest }}"}
    assert [step.get("id") for step in _steps(job) if "id" in step] == ["v"]
    script = "\n".join(_runs(job))
    assert "make -s print-python-versions" in script
    assert "make -s print-lowest-python" in script
    assert "$GITHUB_OUTPUT" in script


def test_tests_job_matrix_comes_from_the_python_versions_output() -> None:
    job = _ci_job("tests")
    assert _needs(job) == ["python-versions"]
    assert _squash(job["strategy"]["matrix"]["python"]) == "${{ fromJSON(needs.python-versions.outputs.all) }}"
    assert set(job["strategy"]["matrix"]) == {"python"}


def test_tests_job_does_not_fail_fast() -> None:
    assert _ci_job("tests")["strategy"]["fail-fast"] is False


def test_tests_job_passes_the_matrix_python_to_setup_uv() -> None:
    steps = _steps_using(_ci_job("tests"), "astral-sh/setup-uv")
    assert len(steps) == 1
    assert _squash((steps[0].get("with") or {}).get("python-version", "")) == "${{ matrix.python }}"


def test_tests_job_installs_with_a_locked_sync_for_the_matrix_python() -> None:
    syncs = _commands(_runs(_ci_job("tests")), r"\buv\s+sync\b")
    assert len(syncs) == 1
    assert syncs[0].startswith("uv sync --locked --all-extras --python")
    assert "matrix.python" in syncs[0]


def test_tests_job_runs_coverage_only_on_the_lowest_version_and_plain_tests_elsewhere() -> None:
    steps = _steps(_ci_job("tests"))
    coverage = [step for step in steps if "make test-coverage" in str(step.get("run", ""))]
    plain = [step for step in steps if "make test-unit" in str(step.get("run", ""))]
    assert len(coverage) == 1
    assert len(plain) == 1
    assert _condition(coverage[0].get("if", "")) == "matrix.python == needs.python-versions.outputs.lowest"
    assert _condition(plain[0].get("if", "")) == "matrix.python != needs.python-versions.outputs.lowest"


# ===========================================================================
# The agent sandbox proof: the sandbox steps of the tests job and the macOS proof job
# ===========================================================================

SANDBOX_STEPS_BY_JOB = {"tests": TESTS_JOB_SANDBOX_STEPS, "sandbox-proof-macos": MACOS_JOB_NAMED_STEPS}


def _named_step(job: dict[str, Any], name: str) -> dict[str, Any]:
    steps = [step for step in _steps(job) if step.get("name") == name]
    assert len(steps) == 1, f"expected exactly one step named {name!r}, found {len(steps)}"
    return steps[0]


def test_tests_job_sandbox_steps_follow_the_gitleaks_install_and_precede_the_test_steps() -> None:
    steps = _steps(_ci_job("tests"))
    names = [step.get("name") for step in steps]
    start = names.index(GITLEAKS_STEP)
    assert names[start : start + 1 + len(TESTS_JOB_SANDBOX_STEPS)] == [GITLEAKS_STEP, *TESTS_JOB_SANDBOX_STEPS]
    test_positions = [index for index, step in enumerate(steps) if "make test-" in str(step.get("run", ""))]
    assert test_positions, "the tests job runs no make test step"
    assert min(test_positions) > start + len(TESTS_JOB_SANDBOX_STEPS)


@pytest.mark.parametrize("package", SANDBOX_PACKAGES)
def test_tests_job_installs_each_sandbox_package_with_apt_after_an_update(package: str) -> None:
    segments = _shell_segments(str(_named_step(_ci_job("tests"), SANDBOX_PACKAGES_STEP)["run"]))
    installs = [index for index, segment in enumerate(segments) if segment.startswith("sudo apt-get install -y")]
    assert segments.count("sudo apt-get update") == 1
    assert len(installs) == 1
    assert segments.index("sudo apt-get update") < installs[0]
    assert package in segments[installs[0]].split()


def test_tests_job_lifts_the_user_namespace_restriction_then_proves_a_namespace_can_be_made() -> None:
    step = _named_step(_ci_job("tests"), USER_NAMESPACES_STEP)
    assert tuple(_shell_segments(str(step["run"]))) == USER_NAMESPACES_COMMANDS


@pytest.mark.parametrize("job_id", list(SANDBOX_STEPS_BY_JOB))
def test_the_sandbox_runtime_is_installed_through_make_in_both_jobs(job_id: str) -> None:
    step = _named_step(_ci_job(job_id), SANDBOX_RUNTIME_STEP)
    assert _squash(step["run"]) == f"make {SANDBOX_RUNTIME_TARGET}"


@pytest.mark.parametrize("job_id", list(SANDBOX_STEPS_BY_JOB))
def test_the_sandbox_steps_run_under_bash_without_a_condition_and_without_a_failure_pass(job_id: str) -> None:
    job = _ci_job(job_id)
    offenders = [
        name
        for name in SANDBOX_STEPS_BY_JOB[job_id]
        if (step := _named_step(job, name)).get("shell") != "bash" or "if" in step or "continue-on-error" in step
    ]
    assert not offenders, f"ci.yml job {job_id}: these sandbox steps are not unconditional bash steps: {offenders}"


@pytest.mark.parametrize("job_id", list(SANDBOX_STEPS_BY_JOB))
def test_the_sandbox_steps_hold_no_version_number(job_id: str) -> None:
    job = _ci_job(job_id)
    offenders = [
        name
        for name in SANDBOX_STEPS_BY_JOB[job_id]
        if SEMVER.search(script := str(_named_step(job, name)["run"])) or PYTHON_VERSION_LITERAL.search(script)
    ]
    assert not offenders, f"ci.yml job {job_id}: these sandbox steps hold a version number: {offenders}"


def test_dot_github_holds_no_sandbox_runtime_version_literal() -> None:
    version = _string_constant(CONSTANTS_REL, SANDBOX_RUNTIME_VERSION_CONSTANT)
    offenders = [
        str(path.relative_to(REPO_ROOT))
        for path in sorted((REPO_ROOT / ".github").rglob("*"))
        if path.is_file() and version in path.read_text(encoding="utf-8")
    ]
    assert not offenders, f"the sandbox runtime version literal appears under .github/: {offenders}"


# ===========================================================================
# Docker for agents: the `tests` job blocks the cloud metadata address, for containers and for the daemon
# ===========================================================================

# The step comes directly after the three sandbox steps and before the test steps. It reads the address from the same
# constant the startup probe uses, so the workflow and the probe cannot drift apart.
METADATA_STEP = "Block the cloud metadata address for containers and the Docker daemon"
METADATA_ADDRESS_CONSTANT = "DOCKER_PROBE_METADATA_ADDRESS"
METADATA_CHAINS = ("DOCKER-USER", "OUTPUT")
TESTS_JOB_TIMEOUT_MINUTES = 30


def _metadata_commands() -> tuple[str, ...]:
    """The five commands of the step, built from the address the startup probe uses (asserted present)."""
    address = _string_constant(CONSTANTS_REL, METADATA_ADDRESS_CONSTANT)
    assert address, f"{METADATA_ADDRESS_CONSTANT} is empty"
    rule = f"-d {address} -j DROP"
    return (
        f"sudo iptables -L {METADATA_CHAINS[0]} -n",
        *(f"sudo iptables -I {chain} {rule}" for chain in METADATA_CHAINS),
        *(f"sudo iptables -C {chain} {rule}" for chain in METADATA_CHAINS),
    )


def test_the_metadata_step_follows_the_three_sandbox_steps_and_precedes_the_test_steps() -> None:
    steps = _steps(_ci_job("tests"))
    names = [step.get("name") for step in steps]
    start = names.index(GITLEAKS_STEP)
    assert names[start : start + 2 + len(TESTS_JOB_SANDBOX_STEPS)] == [
        GITLEAKS_STEP,
        *TESTS_JOB_SANDBOX_STEPS,
        METADATA_STEP,
    ]
    test_positions = [index for index, step in enumerate(steps) if "make test-" in str(step.get("run", ""))]
    assert min(test_positions) > start + 1 + len(TESTS_JOB_SANDBOX_STEPS)


def test_the_metadata_step_is_an_unconditional_bash_step_that_uses_no_action() -> None:
    step = _named_step(_ci_job("tests"), METADATA_STEP)
    assert step.get("shell") == "bash"
    assert not {"if", "uses", "continue-on-error"} & set(step)


def test_the_metadata_step_lists_the_chain_inserts_the_two_rules_and_checks_both() -> None:
    step = _named_step(_ci_job("tests"), METADATA_STEP)
    assert tuple(_shell_segments(str(step["run"]))) == _metadata_commands()


def test_the_metadata_step_names_the_probe_address_and_no_other_address() -> None:
    address = _string_constant(CONSTANTS_REL, METADATA_ADDRESS_CONSTANT)
    script = str(_named_step(_ci_job("tests"), METADATA_STEP)["run"])
    assert script.count(address) == 4
    assert not re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", script.replace(address, ""))


def test_the_metadata_step_holds_no_python_or_tool_version_literal() -> None:
    address = _string_constant(CONSTANTS_REL, METADATA_ADDRESS_CONSTANT)
    script = str(_named_step(_ci_job("tests"), METADATA_STEP)["run"]).replace(address, "")
    assert not SEMVER.search(script)
    assert not PYTHON_VERSION_LITERAL.search(script)


def test_no_other_job_holds_the_metadata_rules() -> None:
    offenders = [
        job_id
        for job_id, job in _jobs(_workflow("ci.yml")).items()
        if job_id != "tests" and any("iptables" in run for run in _runs(job))
    ]
    assert not offenders, f"ci.yml jobs other than `tests` change the firewall: {offenders}"


def test_the_tests_job_has_an_integer_timeout_equal_to_the_macos_jobs() -> None:
    timeout = _ci_job("tests").get("timeout-minutes")
    assert isinstance(timeout, int) and not isinstance(timeout, bool), f"timeout-minutes is {timeout!r}"
    assert timeout == TESTS_JOB_TIMEOUT_MINUTES == _ci_job("sandbox-proof-macos")["timeout-minutes"]


def test_the_macos_proof_job_runs_on_macos_15_with_a_timeout_and_without_a_condition() -> None:
    job = _ci_job("sandbox-proof-macos")
    assert job["runs-on"] == "macos-15"
    timeout = job.get("timeout-minutes")
    assert isinstance(timeout, int) and not isinstance(timeout, bool) and timeout > 0, f"timeout-minutes is {timeout!r}"
    assert "if" not in job
    assert "continue-on-error" not in job


def test_the_macos_proof_job_runs_checkout_setup_uv_sync_and_the_named_steps_in_order() -> None:
    job = _ci_job("sandbox-proof-macos")
    labels = [
        step.get("name") or str(step.get("uses", "")).split("@")[0] or _squash(step["run"]) for step in _steps(job)
    ]
    assert labels == [
        "actions/checkout",
        "astral-sh/setup-uv",
        MACOS_JOB_SYNC,
        *MACOS_JOB_NAMED_STEPS,
    ]


def test_the_macos_proof_job_uses_only_checkout_and_setup_uv() -> None:
    job = _ci_job("sandbox-proof-macos")
    used = {str(step["uses"]).split("@")[0] for step in _steps(job) if "uses" in step}
    assert used == MACOS_JOB_ACTIONS


def test_the_macos_proof_job_selects_the_lowest_supported_python_as_the_tests_job_selects_its_own() -> None:
    """The interpreter comes from the `python-versions` job, so the workflow names no version and the sync cannot
    build a locked dependency from source for a newer interpreter that has no wheel for it."""
    job = _ci_job("sandbox-proof-macos")
    assert _needs(job) == ["python-versions"]
    setup = _steps_using(job, "astral-sh/setup-uv")
    assert len(setup) == 1
    assert _squash((setup[0].get("with") or {}).get("python-version", "")) == MACOS_JOB_PYTHON
    syncs = _commands(_runs(job), r"\buv\s+sync\b")
    assert [_squash(sync) for sync in syncs] == [MACOS_JOB_SYNC]


def test_the_macos_proof_job_installs_gitleaks_exactly_as_the_tests_job_does() -> None:
    macos = _named_step(_ci_job("sandbox-proof-macos"), GITLEAKS_STEP)
    tests = _named_step(_ci_job("tests"), GITLEAKS_STEP)
    assert macos["run"] == tests["run"]


def test_the_macos_proof_job_runs_the_proof_file_through_the_locked_environment() -> None:
    step = _named_step(_ci_job("sandbox-proof-macos"), SANDBOX_PROOF_STEP)
    assert _squash(step["run"]) == SANDBOX_PROOF_COMMAND


@pytest.mark.parametrize("workflow", WORKFLOW_NAMES)
def test_no_workflow_contains_a_python_version_literal(workflow: str) -> None:
    text = _read_text(f".github/workflows/{workflow}")
    offenders = [
        f"line {number}: {line.strip()}"
        for number, line in enumerate(text.splitlines(), start=1)
        if PYTHON_VERSION_LITERAL.search(line)
    ]
    assert not offenders, f"{workflow} holds a Python version literal (AC-72, D61): {offenders}"


# ===========================================================================
# AC-51: the Secret scan (gitleaks) job
# ===========================================================================


def test_secret_scan_checks_out_full_history() -> None:
    checkouts = _steps_using(_ci_job("secret-scan"), "actions/checkout")
    assert len(checkouts) == 1
    assert (checkouts[0].get("with") or {}).get("fetch-depth") == 0


def test_secret_scan_reads_the_gitleaks_version_from_make() -> None:
    script = "\n".join(_runs(_ci_job("secret-scan")))
    assert "make -s print-gitleaks-version" in script
    assert "GITLEAKS_VERSION=" in script
    assert "$GITHUB_ENV" in script


def test_secret_scan_uses_the_gitleaks_action_pinned_by_sha_without_comments_or_artifacts() -> None:
    steps = _steps_using(_ci_job("secret-scan"), "gitleaks/gitleaks-action")
    assert len(steps) == 1
    assert PINNED_SPEC.match(steps[0]["uses"]), f"gitleaks-action is not pinned by a 40-hex SHA: {steps[0]['uses']}"
    env = steps[0].get("env") or {}
    assert env.get("GITLEAKS_ENABLE_COMMENTS") == "false"
    assert env.get("GITLEAKS_ENABLE_UPLOAD_ARTIFACT") == "false"
    assert env.get("GITLEAKS_ENABLE_SUMMARY") == "true"


def test_secret_scan_job_has_no_guard_and_never_writes() -> None:
    job = _ci_job("secret-scan")
    assert "if" not in job, "the secret scan must run for every PR, drafts included (AC-51)"
    permissions = job.get("permissions") or {}
    assert permissions.get("contents") == "read"
    assert "write" not in permissions.values()


# ===========================================================================
# Fail-closed step scripts: python-versions step `v` and the secret-scan GITLEAKS_VERSION step
# ===========================================================================

# What `shell: bash` runs: `bash --noprofile --norc -eo pipefail {0}` (GitHub Actions documentation).
BASH_STEP_COMMAND = ["bash", "--noprofile", "--norc", "-eo", "pipefail"]

# A stand-in for make. STUB_EXIT_<TARGET> and STUB_OUT_<TARGET> (target upper-cased, dashes as
# underscores) set the exit status and stdout of the one `make [-flags] <target>` call.
STUB_MAKE = """\
#!/usr/bin/env bash
target=""
for arg in "$@"; do
  case "$arg" in
    -*) ;;
    *) target="$arg"; break ;;
  esac
done
key=$(printf '%s' "$target" | tr 'a-z-' 'A-Z_')
exit_var="STUB_EXIT_${key}"
out_var="STUB_OUT_${key}"
if [ -z "${!out_var+x}" ] && [ -z "${!exit_var+x}" ]; then
  echo "stub make: unexpected target '$target'" >&2
  exit 99
fi
code="${!exit_var:-0}"
if [ "$code" != "0" ]; then
  echo "stub make: $target failed" >&2
  exit "$code"
fi
printf '%s\\n' "${!out_var-}"
"""

# Stub inputs (what a healthy make would print), not facts about this repository.
STUB_ALL_VERSIONS = '["3.12","3.13","3.14"]'
STUB_LOWEST_VERSION = "3.12"
STUB_GITLEAKS_VERSION = "8.30.1"
PYTHON_VERSIONS_STUB_ENV = {
    "STUB_OUT_PRINT_PYTHON_VERSIONS": STUB_ALL_VERSIONS,
    "STUB_OUT_PRINT_LOWEST_PYTHON": STUB_LOWEST_VERSION,
}


def _step_script(job: dict[str, Any], description: str, matches: Callable[[dict[str, Any]], bool]) -> str:
    steps = [step for step in _steps(job) if matches(step)]
    assert len(steps) == 1, f"expected exactly one step {description}, found {len(steps)}"
    assert steps[0].get("shell") == "bash", f"the step {description} must set `shell: bash`"
    return str(steps[0]["run"])


def _python_versions_script() -> str:
    return _step_script(_ci_job("python-versions"), "with id `v`", lambda step: step.get("id") == "v")


def _gitleaks_env_script() -> str:
    return _step_script(
        _ci_job("secret-scan"),
        "that writes GITLEAKS_VERSION to $GITHUB_ENV",
        lambda step: "GITHUB_ENV" in str(step.get("run", "")),
    )


def _run_step_script(
    tmp_path: Path, script: str, *, output_variable: str, stub_env: dict[str, str]
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run a step script with bash -eo pipefail, a stub make first on PATH and an empty output file."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "make"
    stub.write_text(STUB_MAKE, encoding="utf-8")
    stub.chmod(0o755)
    script_path = tmp_path / "step.sh"
    script_path.write_text(script + "\n", encoding="utf-8")
    output = tmp_path / "output.txt"
    output.write_text("", encoding="utf-8")
    env = {
        **_clean_env(),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        output_variable: str(output),
        **stub_env,
    }
    result = _run_command([*BASH_STEP_COMMAND, str(script_path)], cwd=tmp_path, env=env)
    return result, output.read_text(encoding="utf-8")


@pytest.mark.functional
@pytest.mark.parametrize(
    ("all_versions", "lowest"),
    [(STUB_ALL_VERSIONS, STUB_LOWEST_VERSION), ('["3.12"]', "3.12"), ('["3.9","3.10","3.11","3.15"]', "3.9")],
    ids=["three-versions", "one-version", "single-and-double-digit-minors"],
)
def test_python_versions_step_writes_both_outputs_when_make_succeeds(
    tmp_path: Path, all_versions: str, lowest: str
) -> None:
    stub_env = {"STUB_OUT_PRINT_PYTHON_VERSIONS": all_versions, "STUB_OUT_PRINT_LOWEST_PYTHON": lowest}
    result, written = _run_step_script(
        tmp_path, _python_versions_script(), output_variable="GITHUB_OUTPUT", stub_env=stub_env
    )
    assert result.returncode == 0, result.stderr
    assert sorted(written.splitlines()) == sorted([f"all={all_versions}", f"lowest={lowest}"])


@pytest.mark.functional
@pytest.mark.parametrize(
    "broken",
    [
        {"STUB_OUT_PRINT_PYTHON_VERSIONS": "garbage"},
        {"STUB_OUT_PRINT_PYTHON_VERSIONS": '["3.12"]\nlowest=evil\nfoo=bar'},
        {"STUB_OUT_PRINT_PYTHON_VERSIONS": r'["3.12\"; id; echo \""]'},
        {"STUB_OUT_PRINT_PYTHON_VERSIONS": '["3.12", "3.13"]'},
        {"STUB_OUT_PRINT_PYTHON_VERSIONS": '["3.x"]'},
        {"STUB_OUT_PRINT_PYTHON_VERSIONS": "[]"},
        {"STUB_OUT_PRINT_LOWEST_PYTHON": "3.12 "},
        {"STUB_OUT_PRINT_LOWEST_PYTHON": "3.x"},
        {"STUB_OUT_PRINT_LOWEST_PYTHON": "v3.12"},
        {"STUB_OUT_PRINT_LOWEST_PYTHON": "3.12\n3.13"},
    ],
    ids=[
        "all-garbage",
        "all-multi-line-with-injected-output",
        "all-quote-breakout",
        "all-spaces",
        "all-non-numeric-minor",
        "all-empty-list",
        "lowest-trailing-space",
        "lowest-non-numeric",
        "lowest-v-prefix",
        "lowest-two-lines",
    ],
)
def test_python_versions_step_rejects_malformed_values_and_writes_nothing(
    tmp_path: Path, broken: dict[str, str]
) -> None:
    # The values go into $GITHUB_OUTPUT and then into a matrix and a `uv sync --python` command, so
    # `all` must be a JSON list of "3.N" strings and `lowest` a bare 3.N, with nothing else on a line.
    result, written = _run_step_script(
        tmp_path,
        _python_versions_script(),
        output_variable="GITHUB_OUTPUT",
        stub_env={**PYTHON_VERSIONS_STUB_ENV, **broken},
    )
    assert result.returncode != 0, f"the step must reject {broken}; wrote {written!r}"
    assert written == "", f"nothing may be written to $GITHUB_OUTPUT for {broken}, got {written!r}"


@pytest.mark.functional
@pytest.mark.parametrize(
    "broken",
    [
        {"STUB_EXIT_PRINT_PYTHON_VERSIONS": "1"},
        {"STUB_EXIT_PRINT_LOWEST_PYTHON": "1"},
        {"STUB_OUT_PRINT_PYTHON_VERSIONS": ""},
        {"STUB_OUT_PRINT_LOWEST_PYTHON": ""},
    ],
    ids=["all-fails", "lowest-fails", "all-empty", "lowest-empty"],
)
def test_python_versions_step_fails_closed_and_never_writes_an_empty_output(
    tmp_path: Path, broken: dict[str, str]
) -> None:
    # `echo "k=$(make ...)"` discards a failing make and publishes `k=`, which makes the
    # `tests` matrix expand over nothing and every Tests (Python X.Y) context go missing.
    result, written = _run_step_script(
        tmp_path,
        _python_versions_script(),
        output_variable="GITHUB_OUTPUT",
        stub_env={**PYTHON_VERSIONS_STUB_ENV, **broken},
    )
    assert result.returncode != 0, f"the step must fail when make fails or prints nothing; wrote {written!r}"
    lines = written.splitlines()
    assert not [line for line in lines if line.endswith("=")], f"empty value written: {lines}"
    assert all(re.fullmatch(r"(all|lowest)=\S.*", line) for line in lines), f"malformed output: {lines}"


@pytest.mark.functional
@pytest.mark.parametrize("version", [STUB_GITLEAKS_VERSION, "10.2.13"])
def test_gitleaks_version_step_exports_a_valid_version(tmp_path: Path, version: str) -> None:
    result, written = _run_step_script(
        tmp_path,
        _gitleaks_env_script(),
        output_variable="GITHUB_ENV",
        stub_env={"STUB_OUT_PRINT_GITLEAKS_VERSION": version},
    )
    assert result.returncode == 0, result.stderr
    assert written == f"GITLEAKS_VERSION={version}\n"


@pytest.mark.functional
@pytest.mark.parametrize(
    "stub_env",
    [
        {"STUB_EXIT_PRINT_GITLEAKS_VERSION": "1"},
        {"STUB_OUT_PRINT_GITLEAKS_VERSION": ""},
        {"STUB_OUT_PRINT_GITLEAKS_VERSION": "latest"},
        {"STUB_OUT_PRINT_GITLEAKS_VERSION": "8.30"},
        {"STUB_OUT_PRINT_GITLEAKS_VERSION": "8.30.1\nBASE_REF=HEAD"},
        {"STUB_OUT_PRINT_GITLEAKS_VERSION": "8.30.1 "},
        {"STUB_OUT_PRINT_GITLEAKS_VERSION": "v8.30.1"},
    ],
    ids=["make-fails", "empty", "latest", "two-part", "multi-line", "trailing-space", "v-prefix"],
)
def test_gitleaks_version_step_rejects_anything_but_major_minor_patch(tmp_path: Path, stub_env: dict[str, str]) -> None:
    # The value goes into $GITHUB_ENV, so a wrong or multi-line value would change later steps.
    result, written = _run_step_script(
        tmp_path, _gitleaks_env_script(), output_variable="GITHUB_ENV", stub_env=stub_env
    )
    assert result.returncode != 0, f"the step must fail on {stub_env}; wrote {written!r}"
    assert written == "", f"nothing may be exported to $GITHUB_ENV, got {written!r}"


# ===========================================================================
# AC-56, AC-57, AC-64: locked installs and the lockfile check
# ===========================================================================


@pytest.mark.parametrize("workflow", WORKFLOW_NAMES)
def test_every_uv_sync_in_a_workflow_is_locked_and_keeps_all_extras(workflow: str) -> None:
    syncs = _commands(_all_runs(_workflow(workflow)), r"(?<![\w-])uv\s+sync\b")
    offenders = [cmd for cmd in syncs if "--locked" not in cmd.split() or "--all-extras" not in cmd.split()]
    assert not offenders, f"{workflow}: uv sync must carry --locked and --all-extras (AC-56, D52): {offenders}"


@pytest.mark.parametrize("workflow", WORKFLOW_NAMES)
def test_every_uv_run_in_a_workflow_is_locked(workflow: str) -> None:
    runs = _commands(_all_runs(_workflow(workflow)), r"(?<![\w-])uv\s+run\b")
    offenders = [cmd for cmd in runs if "--locked" not in cmd.split()]
    assert not offenders, f"{workflow}: uv run must carry --locked (AC-64, D58): {offenders}"


@pytest.mark.parametrize("job_id", SYNC_JOBS)
def test_ci_job_installs_the_project_with_a_locked_sync(job_id: str) -> None:
    syncs = _commands(_runs(_ci_job(job_id)), r"(?<![\w-])uv\s+sync\b")
    assert syncs, f"ci.yml job {job_id} installs nothing with uv sync"
    assert all(cmd.startswith("uv sync --locked --all-extras") for cmd in syncs), syncs


def test_lockfile_check_job_runs_make_lock_check_without_a_guard() -> None:
    job = _ci_job("lockfile-check")
    assert [_squash(run) for run in _runs(job)] == ["make lock-check"]
    assert "if" not in job


# ===========================================================================
# AC-43, AC-60, AC-61, AC-62: pins, uv installation and credentials in every workflow
# ===========================================================================


@pytest.mark.parametrize("workflow", WORKFLOW_NAMES)
def test_every_uses_is_a_40_hex_sha_followed_by_a_semver_comment(workflow: str) -> None:
    lines = _uses_lines(workflow)
    assert sorted(line.spec for line in lines) == sorted(_parsed_uses(workflow)), "every uses: is on its own line"
    offenders = [
        f"line {line.number}: {line.spec} # {line.comment}"
        for line in lines
        if not PINNED_SPEC.match(line.spec) or not VERSION_COMMENT.match(line.comment or "")
    ]
    assert not offenders, f"{workflow}: uses must be <owner>/<repo>@<40-hex> # vX.Y.Z (AC-43, AC-61): {offenders}"


@pytest.mark.parametrize("action", SINGLE_PIN_ACTIONS)
def test_shared_actions_use_one_sha_across_all_workflows(action: str) -> None:
    shas = {
        match["sha"]
        for name in WORKFLOW_NAMES
        for line in _uses_lines(name)
        if (match := PINNED_SPEC.match(line.spec)) and match["repo"] == action and not match["subpath"]
    }
    assert len(shas) == 1, f"{action} must have exactly one distinct SHA across all workflows, got {sorted(shas)}"


def test_codeql_action_steps_share_one_sha() -> None:
    shas = {
        match["sha"]
        for line in _uses_lines("codeql-analysis.yml")
        if (match := PINNED_SPEC.match(line.spec)) and match["repo"] == "github/codeql-action"
    }
    assert len(shas) == 1, f"github/codeql-action init and analyze must share one SHA, got {sorted(shas)}"


# AC-62 exempts release.yml, which keeps the App token in the checkout's git config because it pushes with it.
CHECKOUT_WORKFLOWS = [name for name in WORKFLOW_NAMES if name != "release.yml"]


@pytest.mark.parametrize("workflow", CHECKOUT_WORKFLOWS)
def test_every_checkout_disables_credential_persistence(workflow: str) -> None:
    offenders = [
        f"{job_id}: {step.get('uses')}"
        for job_id, job in _jobs(_workflow(workflow)).items()
        for step in _steps_using(job, "actions/checkout")
        if (step.get("with") or {}).get("persist-credentials") not in (False, "false")
    ]
    assert not offenders, f"{workflow}: checkout must set persist-credentials: false (AC-62): {offenders}"


@pytest.mark.parametrize("workflow", WORKFLOW_NAMES)
def test_every_setup_uv_step_reads_the_pinned_version_and_requires_checksums(workflow: str) -> None:
    offenders = []
    for job_id, job in _jobs(_workflow(workflow)).items():
        for step in _steps_using(job, "astral-sh/setup-uv"):
            inputs = step.get("with") or {}
            if inputs.get("version-file") != "pyproject.toml" or inputs.get("require-checksums") != "true":
                offenders.append(f"{job_id}: with={inputs}")
            if "version" in inputs:
                offenders.append(f"{job_id}: sets the version input")
    assert not offenders, f"{workflow}: setup-uv must use version-file and require-checksums (AC-60, D54): {offenders}"


@pytest.mark.parametrize("job_id", SETUP_UV_JOBS)
def test_ci_job_installs_uv_with_setup_uv(job_id: str) -> None:
    assert len(_steps_using(_ci_job(job_id), "astral-sh/setup-uv")) == 1


@pytest.mark.parametrize("workflow", WORKFLOW_NAMES)
def test_no_workflow_installs_uv_another_way(workflow: str) -> None:
    match = UV_INSTALL_ELSEWHERE.search(_read_text(f".github/workflows/{workflow}"))
    assert match is None, f"{workflow} installs uv outside setup-uv (AC-60): {match and match.group(0)}"


def test_uv_required_version_is_an_exact_pin() -> None:
    # AC-60, D54. The helper fails with the AC-60 message when the pin is missing or is not ==X.Y.Z. The value itself
    # is not asserted here: pyproject.toml is its one source and the D17 docs tests derive it from there.
    assert _pinned_uv_version()


def test_codeql_job_name_and_inputs_are_unchanged() -> None:
    jobs = _jobs(_workflow("codeql-analysis.yml"))
    assert [job.get("name") for job in jobs.values()] == ["Analyze (python)"]
    job = next(iter(jobs.values()))
    assert job["permissions"] == {"security-events": "write", "actions": "read", "contents": "read"}
    init = _steps_using(job, "github/codeql-action/init")
    analyze = _steps_using(job, "github/codeql-action/analyze")
    assert [step["with"] for step in init] == [{"languages": "python"}]
    assert [step["with"] for step in analyze] == [{"category": "/language:python"}]


# ===========================================================================
# AC-59, AC-50: the gitleaks pin
# ===========================================================================


def test_constants_define_the_gitleaks_version_and_commit() -> None:
    version = _string_constant(CONSTANTS_REL, "GITLEAKS_VERSION")
    commit = _string_constant(CONSTANTS_REL, "GITLEAKS_COMMIT")
    assert SEMVER.fullmatch(version), f"GITLEAKS_VERSION is not X.Y.Z: {version!r}"
    assert re.fullmatch(r"[0-9a-f]{40}", commit), f"GITLEAKS_COMMIT is not a 40-hex commit: {commit!r}"


def test_makefile_holds_no_gitleaks_version_literal() -> None:
    version = _string_constant(CONSTANTS_REL, "GITLEAKS_VERSION")
    text = _makefile_text()
    assert version not in text, "the Makefile must not copy GITLEAKS_VERSION (AC-59)"
    offenders = [line for line in text.splitlines() if "gitleaks" in line.lower() and SEMVER.search(line)]
    assert not offenders, f"the Makefile holds a gitleaks version literal: {offenders}"


@pytest.mark.functional
def test_make_print_gitleaks_version_prints_the_constant() -> None:
    result = _make("-s", "print-gitleaks-version")
    assert result.returncode == 0, result.stderr
    assert result.stdout == _string_constant(CONSTANTS_REL, "GITLEAKS_VERSION") + "\n"


def test_gitleaks_hook_rev_and_frozen_comment_equal_the_constants() -> None:
    text = _read_text(".pre-commit-config.yaml")
    match = re.search(
        r"repo:\s*"
        + re.escape(GITLEAKS_REPO_URL)
        + r"\s*\n\s*rev:\s*(?P<rev>\S+)[ \t]+#[ \t]*frozen:[ \t]*(?P<tag>\S+)[ \t]*$",
        text,
        re.MULTILINE,
    )
    assert match, "the gitleaks repo block needs `rev: <40-hex>  # frozen: v<version>` (AC-49, AC-50)"
    assert match["rev"] == _string_constant(CONSTANTS_REL, "GITLEAKS_COMMIT")
    assert match["tag"] == "v" + _string_constant(CONSTANTS_REL, "GITLEAKS_VERSION")
    assert _gitleaks_repo()["rev"] == match["rev"]


def test_dot_github_holds_no_gitleaks_binary_version_literal() -> None:
    # AC-50: the action's own `# vX.Y.Z` comment is the action version, not the binary version.
    version = _string_constant(CONSTANTS_REL, "GITLEAKS_VERSION")
    offenders = []
    for path in sorted(p for p in (REPO_ROOT / ".github").rglob("*") if p.is_file()):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            uses = USES_LINE.match(line)
            is_action_line = bool(uses and uses["spec"].startswith("gitleaks/gitleaks-action@"))
            if version in line or ("gitleaks" in line.lower() and SEMVER.search(line) and not is_action_line):
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{number}")
    assert not offenders, f"gitleaks binary version literal under .github/: {offenders}"


# ===========================================================================
# AC-49: .pre-commit-config.yaml
# ===========================================================================


def test_pre_commit_keeps_the_existing_local_hooks() -> None:
    repos = _load_yaml(".pre-commit-config.yaml")["repos"]
    local_hooks = {hook["id"]: hook for repo in repos if repo["repo"] == "local" for hook in repo["hooks"]}
    for hook_id, entry in EXISTING_LOCAL_HOOKS.items():
        assert hook_id in local_hooks, f"existing hook {hook_id} was removed (AC-49)"
        assert local_hooks[hook_id]["entry"] == entry
    assert local_hooks["pre-push-validate"]["stages"] == ["pre-push"]


def test_pre_commit_gitleaks_repo_follows_the_two_local_repos() -> None:
    repos = _load_yaml(".pre-commit-config.yaml")["repos"]
    names = [repo["repo"] for repo in repos]
    assert names == ["local", "local", GITLEAKS_REPO_URL]


def test_pre_commit_gitleaks_rev_is_a_40_hex_commit() -> None:
    assert re.fullmatch(r"[0-9a-f]{40}", str(_gitleaks_repo()["rev"]))


def test_pre_commit_gitleaks_hooks_run_at_pre_commit_and_pre_push() -> None:
    hooks = _gitleaks_repo()["hooks"]
    assert [(hook["id"], hook.get("alias"), hook["stages"]) for hook in hooks] == [
        ("gitleaks", None, ["pre-commit"]),
        ("gitleaks", "gitleaks-push", ["pre-push"]),
    ]
    assert "entry" not in hooks[0], "the pre-commit hook uses the upstream entry unchanged (Section 4.8)"
    # A secret added and removed inside one push leaves an empty net diff, and pre-commit skips a
    # hook that has no files to check; the pre-push gitleaks hook reads commits, not files, so it
    # always runs.
    assert hooks[1].get("always_run") is True, "gitleaks-push must set always_run: true"
    assert hooks[1].get("pass_filenames") is False, "gitleaks-push must set pass_filenames: false"


def test_pre_commit_gitleaks_push_entry_passes_redact_and_builds_log_opts_from_the_refs() -> None:
    entry = _squash(_gitleaks_push_hook()["entry"])
    assert "--redact" in entry
    assert "--log-opts" in entry
    assert "PRE_COMMIT_FROM_REF" in entry
    assert "PRE_COMMIT_TO_REF" in entry
    assert "origin/main" in entry


ZERO_SHA = "0" * 40


def _probe_git(repo: Path, *args: str) -> str:
    """Run plain git in a throwaway repository; any identity is the one git resolves for it."""
    result = _run_command(["git", *args], cwd=repo, env=_clean_env())
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result.stdout.strip()


def _init_probe_repo(repo: Path) -> tuple[str, str]:
    """Create a repository with two commits, built with plumbing so no hook runs; return (base, head)."""
    repo.mkdir()
    _probe_git(repo, "init", "-q")
    ensure_identity(repo, env=_clean_env())
    tree = _probe_git(repo, "write-tree")
    base = _probe_git(repo, "commit-tree", tree, "-m", "base")
    head = _probe_git(repo, "commit-tree", tree, "-p", base, "-m", "head")
    _probe_git(repo, "update-ref", "HEAD", head)
    return base, head


def _run_push_entry(
    tmp_path: Path, repo: Path, from_ref: str, to_ref: str | None
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run the gitleaks-push hook entry inside ``repo`` against a stub gitleaks that records its arguments.

    ``to_ref`` ``None`` leaves ``PRE_COMMIT_TO_REF`` unset.
    """
    args_file = tmp_path / "gitleaks-args.txt"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "gitleaks"
    stub.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$@" > "$GITLEAKS_ARGS_FILE"\n', encoding="utf-8")
    stub.chmod(0o755)
    env = {
        **_clean_env(),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GITLEAKS_ARGS_FILE": str(args_file),
        "PRE_COMMIT_FROM_REF": from_ref,
        **({} if to_ref is None else {"PRE_COMMIT_TO_REF": to_ref}),
    }
    return _run_command(shlex.split(_gitleaks_push_hook()["entry"]), cwd=repo, env=env), args_file


def _scanned_range(args_file: Path) -> str:
    args = args_file.read_text(encoding="utf-8").splitlines()
    assert args[0] == "git"
    assert "--redact" in args
    option = next(index for index, arg in enumerate(args) if arg.startswith("--log-opts"))
    return args[option].partition("=")[2] if "=" in args[option] else args[option + 1]


@pytest.mark.functional
@pytest.mark.parametrize("case", ["remote-base", "no-base", "zero-base", "named-base"])
def test_pre_commit_gitleaks_push_entry_scans_exactly_the_pushed_range(tmp_path: Path, case: str) -> None:
    # Section 4.8 semantics 2: scan the commits being pushed, or origin/main when there is no base.
    repo = tmp_path / "repo"
    base, head = _init_probe_repo(repo)
    if case != "remote-base":
        _probe_git(repo, "update-ref", "refs/remotes/origin/main", base)
    if case == "named-base":
        _probe_git(repo, "update-ref", "refs/remotes/origin/release", base)
    from_ref, expected = {
        "remote-base": (base, f"{base}..{head}"),
        "no-base": ("", f"origin/main..{head}"),
        "zero-base": (ZERO_SHA, f"origin/main..{head}"),
        "named-base": ("origin/release", f"origin/release..{head}"),
    }[case]
    result, args_file = _run_push_entry(tmp_path, repo, from_ref, head)
    assert result.returncode == 0, result.stderr
    assert _scanned_range(args_file) == expected


@pytest.mark.functional
@pytest.mark.parametrize(
    ("from_ref", "unresolved"),
    [
        ("", "origin/main"),
        (ZERO_SHA, "origin/main"),
        ("does-not-exist-ref", "does-not-exist-ref"),
    ],
    ids=["no-base-no-origin-main", "zero-base-no-origin-main", "unknown-explicit-base"],
)
def test_pre_commit_gitleaks_push_entry_fails_closed_when_the_base_cannot_be_resolved(
    tmp_path: Path, from_ref: str, unresolved: str
) -> None:
    # `gitleaks git --log-opts="<unknown>..HEAD"` logs `unknown revision`, scans nothing and exits 0:
    # the entry must refuse to scan instead of reporting a clean push.
    repo = tmp_path / "repo"
    base, head = _init_probe_repo(repo)
    if unresolved != "origin/main":
        _probe_git(repo, "update-ref", "refs/remotes/origin/main", base)  # present, so no silent fallback
    result, args_file = _run_push_entry(tmp_path, repo, from_ref, head)
    assert result.returncode != 0, "the entry must fail when the scan base cannot be resolved"
    assert f"gitleaks-push: cannot resolve {unresolved}" in result.stderr
    assert not args_file.exists(), "gitleaks must not run when the base cannot be resolved"


@pytest.mark.functional
def test_pre_commit_gitleaks_push_entry_fails_closed_when_the_to_ref_cannot_be_resolved(tmp_path: Path) -> None:
    # The same silent clean scan happens for `<base>..<unknown>`, so the pushed tip must resolve too.
    repo = tmp_path / "repo"
    base, _ = _init_probe_repo(repo)
    result, args_file = _run_push_entry(tmp_path, repo, base, "does-not-exist-to")
    assert result.returncode != 0, "the entry must fail when the pushed tip cannot be resolved"
    assert "gitleaks-push: cannot resolve does-not-exist-to" in result.stderr
    assert not args_file.exists(), "gitleaks must not run when the pushed tip cannot be resolved"


def _pre_commit_exported_variables() -> list[str]:
    """Every ``PRE_COMMIT*`` variable that ``pre-commit run`` exports to its hooks.

    pre-commit assigns them as ``environ["NAME"] = ...`` in ``pre_commit.commands.run``, so the
    installed module is parsed with ``ast`` (never imported) and the names are read, not remembered.
    A pre-push hook gets the ones for the pushed range and remote, and the ``PRE_COMMIT`` flag.
    """
    spec = importlib.util.find_spec("pre_commit.commands.run")
    assert spec is not None
    assert spec.origin is not None, "pre_commit.commands.run has no source file"
    tree = ast.parse(Path(spec.origin).read_text(encoding="utf-8"))
    names = {
        target.slice.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Subscript)
        and isinstance(target.value, ast.Name)
        and target.value.id == "environ"
        and isinstance(target.slice, ast.Constant)
        and isinstance(target.slice.value, str)
        and target.slice.value.startswith("PRE_COMMIT")
    }
    assert names, "no PRE_COMMIT variable assignment was found in pre_commit.commands.run"
    read_by_entry = set(re.findall(r"PRE_COMMIT_[A-Z_]+", _gitleaks_push_hook()["entry"]))
    assert read_by_entry <= names, (
        f"the gitleaks-push entry reads {read_by_entry - names}, which pre-commit does not export"
    )
    return sorted(names)


@pytest.mark.parametrize("name", _pre_commit_exported_variables())
def test_clean_env_drops_every_variable_pre_commit_exports_to_a_hook(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    # Inside `git push` the pre-push hook runs `make validate` with these set, so a test that built
    # its subprocess environment from os.environ would answer differently there than outside a hook.
    monkeypatch.setenv(name, "leaked-from-the-running-hook")
    leaked = sorted(key for key in _clean_env() if key.startswith("PRE_COMMIT"))
    assert leaked == [], f"_clean_env() kept {leaked} while {name} was set"


def _assert_scans_up_to_head(tmp_path: Path, to_ref: str | None) -> None:
    repo = tmp_path / "repo"
    base, head = _init_probe_repo(repo)
    result, args_file = _run_push_entry(tmp_path, repo, base, to_ref)
    assert result.returncode == 0, result.stderr
    assert _scanned_range(args_file) in {f"{base}..HEAD", f"{base}..{head}"}


@pytest.mark.functional
@pytest.mark.parametrize("to_ref", [None, ""], ids=["unset-to-ref", "empty-to-ref"])
def test_pre_commit_gitleaks_push_entry_scans_up_to_head_when_there_is_no_to_ref(
    tmp_path: Path, to_ref: str | None
) -> None:
    _assert_scans_up_to_head(tmp_path, to_ref)


HOOK_LEAKED_SHA = "1" * 40  # the shape of the pushed sha a real hook exports, absent from every probe repository


@pytest.mark.functional
def test_pre_commit_gitleaks_push_entry_ignores_the_range_of_a_hook_that_is_running_the_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The pre-push hook of this repository runs `make validate`, so the process running this test
    # carries the pushed range of the real push; an unset to-ref must still mean HEAD of the probe.
    monkeypatch.setenv("PRE_COMMIT_FROM_REF", HOOK_LEAKED_SHA)
    monkeypatch.setenv("PRE_COMMIT_TO_REF", HOOK_LEAKED_SHA)
    _assert_scans_up_to_head(tmp_path, None)


@pytest.mark.functional
def test_pre_commit_config_validates() -> None:
    result = _run_command([sys.executable, "-m", "pre_commit", "validate-config", ".pre-commit-config.yaml"])
    assert result.returncode == 0, result.stdout + result.stderr


# ===========================================================================
# AC-21, AC-43, AC-61, AC-62: .github/workflows/merge-to-main.yml (Section 4.3)
# ===========================================================================


def _merge_job() -> dict[str, Any]:
    jobs = _jobs(_workflow(MERGE_WORKFLOW))
    assert list(jobs) == ["merge"], f"{MERGE_WORKFLOW} must hold the one job `merge`, got {list(jobs)}"
    return jobs["merge"]


def _merge_step(name: str) -> dict[str, Any]:
    steps = [step for step in _steps(_merge_job()) if step.get("name") == name]
    assert len(steps) == 1, f"{MERGE_WORKFLOW} needs exactly one step named {name!r}, found {len(steps)}"
    return steps[0]


@pytest.mark.parametrize("name", [*PR_A_WORKFLOWS, *PR_B_WORKFLOWS, *PR_C_WORKFLOWS])
def test_every_workflow_the_contracts_name_exists(name: str) -> None:
    assert (WORKFLOWS_DIR / name).is_file(), f".github/workflows/{name} is missing"
    assert name in WORKFLOW_NAMES, f"the parametrised contracts skip {name}"


def test_ac21_the_merge_workflow_is_dispatch_only_and_named_merge_to_main() -> None:
    doc = _workflow(MERGE_WORKFLOW)
    assert set(_triggers(doc)) == {"workflow_dispatch"}, "merge-to-main.yml must be workflow_dispatch only"
    assert doc["name"] == "Merge to main"


def test_ac21_the_merge_workflow_reads_the_repository_and_serialises_with_the_other_main_writers() -> None:
    doc = _workflow(MERGE_WORKFLOW)
    assert doc["permissions"] == {"contents": "read"}
    assert doc["concurrency"] == {"group": "main-writer", "cancel-in-progress": False}


def test_ac21_the_merge_job_runs_in_the_release_environment_with_no_permissions_of_its_own() -> None:
    job = _merge_job()
    assert job["name"] == "Merge to main"
    assert job["environment"] == "release"
    assert job["runs-on"] == "ubuntu-24.04"
    assert job["timeout-minutes"] == 10
    assert "permissions" not in job, "the job must not widen the workflow's read-only permissions"
    assert "if" not in job


def test_the_merge_job_has_the_three_steps_in_the_documented_order() -> None:
    names = [step.get("name") for step in _steps(_merge_job())]
    assert names == [
        "Mint the release App token",
        "Check out main (trusted gate code and rules)",
        "Merge through the gate",
    ]


def test_ac21_the_app_token_step_requests_exactly_the_four_documented_permissions() -> None:
    # actionlint does not check the inputs of this action, so a missing, extra or typo'd key passes lint:
    # a widened token (an owner, repositories or an extra permission) is the failure this test exists for.
    step = _merge_step("Mint the release App token")
    assert step["id"] == "app"
    assert str(step["uses"]).startswith("actions/create-github-app-token@")
    assert {key: _squash(value) for key, value in step["with"].items()} == APP_TOKEN_INPUTS
    assert set(step) == {"name", "id", "uses", "with"}


def test_ac21_the_gate_code_comes_from_main_and_the_checkout_keeps_no_credentials() -> None:
    step = _merge_step("Check out main (trusted gate code and rules)")
    assert str(step["uses"]).startswith("actions/checkout@")
    assert step["with"] == {"ref": "main", "persist-credentials": False}


@pytest.mark.parametrize(("action", "pin"), list(MERGE_WORKFLOW_PINS.items()))
def test_the_merge_workflow_pins_each_action_to_its_documented_sha_and_release(
    action: str, pin: tuple[str, str]
) -> None:
    lines = [line for line in _uses_lines(MERGE_WORKFLOW) if line.spec.startswith(f"{action}@")]
    assert [(line.spec, line.comment) for line in lines] == [(f"{action}@{pin[0]}", pin[1])]


def test_the_merge_workflow_uses_only_the_two_documented_actions() -> None:
    used = {line.spec.partition("@")[0] for line in _uses_lines(MERGE_WORKFLOW)}
    assert used == set(MERGE_WORKFLOW_PINS)


def test_ac21_the_merge_step_reaches_the_tool_only_through_env_and_quoted_arguments() -> None:
    step = _merge_step("Merge through the gate")
    assert step["shell"] == "bash"
    assert {key: _squash(value) for key, value in step["env"].items()} == MERGE_STEP_ENV
    assert _squash(step["run"]) == MERGE_STEP_SCRIPT


@pytest.mark.parametrize("workflow", WORKFLOW_NAMES)
def test_no_run_script_interpolates_an_input_or_an_event_value(workflow: str) -> None:
    # Section 3.6.3: values reach a script only through `env:`, so a title, a branch or an input never becomes shell.
    offenders = [run for run in _all_runs(_workflow(workflow)) if UNTRUSTED_EXPRESSION.search(run)]
    assert not offenders, f"{workflow}: run scripts interpolate an input or an event value: {offenders}"


def test_the_inputs_of_the_merge_workflow_reach_the_job_only_through_the_env_of_its_last_step() -> None:
    text = _read_text(f".github/workflows/{MERGE_WORKFLOW}")
    code = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    used = [line.strip() for line in code if re.search(r"\$\{\{[^}]*\binputs\.", line)]
    assert used == [f"{key}: {value}" for key, value in MERGE_STEP_ENV.items() if "inputs." in value]


@pytest.mark.parametrize("name", ["GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_PATH", "GITHUB_STATE"])
def test_the_merge_workflow_writes_no_runner_command_file(name: str) -> None:
    # A step that writes these files must assign a command's result to a variable and check its shape first; this
    # workflow has no such step, so any mention is a new risk that needs that care.
    assert name not in _read_text(f".github/workflows/{MERGE_WORKFLOW}")


MERGE_ARGV_STUB = """\
#!/usr/bin/env bash
printf '%s\\0' "$@" > "$STUB_ARGV_FILE"
"""
MERGE_RUN_URL = "https://github.com/o/r/actions/runs/1"
INJECTED_VALUES = {
    "separator": "7; touch {marker}",
    "substitution": "$(touch {marker})",
    "backtick": "`touch {marker}`",
    "quote": '7" ; touch {marker} ; echo "',
    "newline": "7\ntouch {marker}",
    "option": "--dry-run",
}


def _run_merge_step(tmp_path: Path, *, pr_number: str, dry_run: str, run_url: str = MERGE_RUN_URL) -> list[str]:
    """Run the merge step's script with bash -eo pipefail and a stub python3; return the arguments it received."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "python3"
    stub.write_text(MERGE_ARGV_STUB, encoding="utf-8")
    stub.chmod(0o755)
    script_path = tmp_path / "step.sh"
    script_path.write_text(str(_merge_step("Merge through the gate")["run"]) + "\n", encoding="utf-8")
    argv_file = tmp_path / "argv"
    env = {
        **_clean_env(),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "o/r",
        "PR_NUMBER": pr_number,
        "DRY_RUN": dry_run,
        "RUN_URL": run_url,
        "STUB_ARGV_FILE": str(argv_file),
    }
    result = _run_command([*BASH_STEP_COMMAND, str(script_path)], cwd=tmp_path, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    return argv_file.read_bytes().decode("utf-8").split("\0")[:-1]


@pytest.mark.functional
@pytest.mark.parametrize(("dry_run", "flags"), [("", []), ("1", ["--dry-run"])], ids=["merge", "dry-run"])
def test_the_merge_step_passes_the_documented_arguments_to_the_tool(
    tmp_path: Path, dry_run: str, flags: list[str]
) -> None:
    argv = _run_merge_step(tmp_path, pr_number="7", dry_run=dry_run)
    assert argv == ["tools/release_ops.py", "merge", "--repo", "o/r", "--pr", "7", "--run-url", MERGE_RUN_URL, *flags]


@pytest.mark.functional
@pytest.mark.parametrize("kind", list(INJECTED_VALUES))
@pytest.mark.parametrize("field", ["pr_number", "run_url"])
def test_the_merge_step_hands_a_hostile_input_to_the_tool_as_one_argument_and_runs_nothing(
    tmp_path: Path, kind: str, field: str
) -> None:
    marker = tmp_path / "pwned"
    value = INJECTED_VALUES[kind].format(marker=marker)
    arguments = {"pr_number": "7", "run_url": MERGE_RUN_URL, field: value}
    argv = _run_merge_step(tmp_path, dry_run="", **arguments)
    assert argv == [
        "tools/release_ops.py",
        "merge",
        "--repo",
        "o/r",
        "--pr",
        arguments["pr_number"],
        "--run-url",
        arguments["run_url"],
    ]
    assert not marker.exists(), "the step ran part of an input as a command"


# ===========================================================================
# AC-65: .github/dependabot.yml (Section 4.6, D56)
# ===========================================================================


def _dependabot_entries() -> list[dict[str, Any]]:
    entries = _load_yaml(".github/dependabot.yml")["updates"]
    assert isinstance(entries, list)
    return entries


def test_ac65_dependabot_is_exactly_the_section_4_6_document() -> None:
    assert _load_yaml(".github/dependabot.yml") == DEPENDABOT_CONFIG


def test_ac65_dependabot_has_one_weekly_github_actions_entry_for_the_root_with_one_group_for_everything() -> None:
    entries = _dependabot_entries()
    actions = [entry for entry in entries if entry["package-ecosystem"] == "github-actions"]
    assert len(actions) == 1
    entry = actions[0]
    assert entry["directory"] == "/"
    assert entry["schedule"] == {"interval": "weekly"}
    assert entry["commit-message"] == {"prefix": "ci", "include": "scope"}
    assert [group["patterns"] for group in entry["groups"].values()] == [["*"]]


def test_ac65_every_dependabot_entry_sets_an_approved_prefix_and_includes_the_scope() -> None:
    allowed = _pyproject()["tool"]["semantic_release"]["commit_parser_options"]["allowed_tags"]
    for entry in _dependabot_entries():
        message = entry["commit-message"]
        assert message["prefix"] in allowed, (
            f"{entry['package-ecosystem']}: prefix {message['prefix']!r} is not an approved type"
        )
        assert message["include"] == "scope"


@pytest.mark.parametrize("title", DEPENDABOT_TITLES)
def test_ac65_a_dependabot_title_validates_with_bump_none(title: str) -> None:
    prefix = _dependabot_entries()[0]["commit-message"]["prefix"]
    assert title.startswith(f"{prefix}(deps): ")
    verdict = ct.validate(title, ct.load_rules(REPO_ROOT / "pyproject.toml"))
    assert verdict.valid, verdict.reason
    assert verdict.bump == ct.BUMP_NONE


# ===========================================================================
# AC-66: .github/CODEOWNERS (Section 4.6, D59)
# ===========================================================================


def test_ac66_codeowners_keeps_its_owner_line_and_points_to_the_merge_path_doc() -> None:
    lines = _read_text(".github/CODEOWNERS").splitlines()
    assert lines == CODEOWNERS_LINES
    assert lines[-1] == "* @matthew-dresden"


def test_ac66_codeowners_no_longer_claims_every_pull_request_needs_an_owner_approval() -> None:
    text = _read_text(".github/CODEOWNERS")
    assert not re.search(r"requires? approval", text, re.IGNORECASE), "the comment still claims an approval is required"
    assert "docs/releasing.md" in text
    assert (REPO_ROOT / "docs" / "releasing.md").is_file()


# ===========================================================================
# AC-42, AC-64, AC-71 and Section 14.3: the Makefile
# ===========================================================================


@pytest.mark.parametrize("target", NEW_MAKE_TARGETS)
def test_makefile_declares_each_new_target_in_phony(target: str) -> None:
    assert target in _phony_targets(_makefile_text()), f".PHONY must list {target}"


@pytest.mark.parametrize(("target", "description"), list(HELP_DESCRIPTIONS.items()))
def test_makefile_help_line_matches_section_14_3(target: str, description: str) -> None:
    help_line = _help_lines(_makefile_text()).get(target)
    assert help_line == description, (
        f"`## {target}:` help line is {help_line!r}, expected {description!r} (Section 14.3)"
    )


def test_test_release_tools_help_line_is_the_section_14_3_text_naming_all_four_modules_in_order() -> None:
    description = _help_lines(_makefile_text()).get("test-release-tools", "")
    assert description == TEST_RELEASE_TOOLS_HELP
    named = [module for module in RELEASE_TOOL_MODULES if f"tools/{module}.py" in description]
    assert named == list(RELEASE_TOOL_MODULES)


@pytest.mark.functional
def test_make_help_lists_every_new_target() -> None:
    result = _make("-s", "help")
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    for target, description in HELP_DESCRIPTIONS.items():
        assert f"  {target}: {description}" in lines
    assert any(line.startswith("  test-release-tools: ") for line in lines)


@pytest.mark.parametrize(("target", "expected"), list(MAKE_RECIPES.items()))
def test_makefile_recipe_matches_section_4_5(target: str, expected: tuple[str, ...]) -> None:
    recipe = [_strip_recipe_prefix(line) for line in _recipe(_makefile_text(), target)]
    assert tuple(_squash(line) for line in recipe) == expected


def test_check_title_recipe_never_expands_the_title_inside_the_shell_string() -> None:
    recipe = " ".join(_recipe(_makefile_text(), "check-title"))
    assert not re.search(r"\$[({]TITLE[)}]", recipe), f"the recipe interpolates the title into the shell: {recipe}"
    assert "--title-env CHECK_TITLE" in recipe


def test_check_title_exports_the_raw_text_of_the_title_for_its_target() -> None:
    # `$(value TITLE)` is the text as typed. make expands command-line variables when it exports
    # them, so TITLE itself must not reach the recipe environment: a `$(shell ...)` in a title
    # would run during that export even though the recipe never mentions it.
    lines = [_squash(line) for line in _makefile_text().splitlines()]
    assert "check-title: export CHECK_TITLE := $(value TITLE)" in lines


# A title is data. The markers are created by `touch` only if a shell or make parsed the title,
# and every title below is valid, so the validator must print it back unchanged.
DATA_TITLES = {
    "backtick": "feat: use `touch {marker}` here",
    "double-quote": 'feat: x" ; touch {marker} ; echo "',
    "make-shell": "feat: $(shell touch {marker})",
    "dollars": "feat: costs $HOME and $5 and $$ in $(HOME)",
}


def _check_title(title: str | None, *, via: str = "command-line") -> subprocess.CompletedProcess[str]:
    """Run `make check-title` through ``_make`` with a clean environment.

    ``via`` chooses how the title is given: as ``TITLE=<title>`` on the make command line or as
    the ``TITLE`` environment variable. ``None`` leaves it unset.
    """
    args = ["check-title"]
    extra_env: dict[str, str] = {}
    if title is not None and via == "environment":
        extra_env["TITLE"] = title
    elif title is not None:
        args.append(f"TITLE={title}")
    return _make(*args, extra_env=extra_env)


@pytest.mark.functional
@pytest.mark.parametrize("via", ["command-line", "environment"])
@pytest.mark.parametrize("kind", list(DATA_TITLES))
def test_make_check_title_treats_the_title_as_data_and_never_runs_it(kind: str, via: str) -> None:
    marker = REPO_ROOT / f".check-title-probe-{kind}"
    title = DATA_TITLES[kind].format(marker=marker.name)
    marker.unlink(missing_ok=True)
    try:
        result = _check_title(title, via=via)
        created = marker.exists()
    finally:
        marker.unlink(missing_ok=True)
    assert not created, f"make check-title ran part of the title as a command ({marker.name} was created)"
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines().count(f"valid: {title}") == 1, result.stdout
    assert "bump: minor" in result.stdout.splitlines()


@pytest.mark.functional
def test_make_check_title_reads_a_title_given_in_the_environment() -> None:
    result = _check_title("feat: x", via="environment")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-2:] == ["valid: feat: x", "bump: minor"]


@pytest.mark.functional
@pytest.mark.parametrize("title", [None, ""], ids=["unset", "empty"])
def test_make_check_title_without_a_title_is_the_empty_title_error(title: str | None) -> None:
    # Section 4.1 E-TITLE-01: the validator exits 1, and make reports `Error 1` and exits 2.
    result = _check_title(title)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "invalid PR title: empty title" in result.stderr
    assert "Error 1" in result.stderr


def test_makefile_validate_includes_the_workflow_lint_and_release_tool_tests() -> None:
    # AC-42, D35
    assert tuple(_prerequisites(_makefile_text(), "validate")) == VALIDATE_PREREQUISITES


def test_makefile_release_tooling_pins_are_exact_and_documented() -> None:
    text = _makefile_text()
    variables = _make_variables(text)
    exclude_newer = variables.get("UVX_EXCLUDE_NEWER", "")
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", exclude_newer), (
        f"UVX_EXCLUDE_NEWER is {exclude_newer!r}"
    )
    for name in ("ACTIONLINT_PY_VERSION", "YAMLLINT_VERSION"):
        value = variables.get(name, "")
        assert re.fullmatch(r"\d+(\.\d+)+", value), f"{name} must be an exact version, got {value!r} (AC-64)"
    comment = "# Release tooling pins: the single source of truth. Workflows call these targets."
    assert comment in text.splitlines(), "the pins block lacks its Section 4.5 comment"


@pytest.mark.parametrize("target", [name for name in NEW_MAKE_TARGETS if name != "lint-workflows"])
def test_makefile_uv_run_lines_added_by_pr_a_are_locked(target: str) -> None:
    runs = _commands(_recipe(_makefile_text(), target), r"(?<![\w-])uv\s+run\b")
    offenders = [cmd for cmd in runs if "--locked" not in cmd.split()]
    assert not offenders, f"make {target}: uv run must carry --locked (AC-64, D58): {offenders}"


def test_makefile_every_uvx_call_pins_an_exact_version_and_exclude_newer() -> None:
    text = _makefile_text()
    variables = _make_variables(text)
    calls = [line for line in text.splitlines() if re.search(r"(?<![\w-])uvx\s", line) and not line.startswith("#")]
    assert calls, "the Makefile runs no uvx tool"
    for call in calls:
        expanded = _expand(call, variables)
        assert "--exclude-newer $(UVX_EXCLUDE_NEWER)" in call, f"uvx call without --exclude-newer: {call}"
        assert re.search(r"[A-Za-z0-9_.-]+==\d+(\.\d+)+(?:\s|$)", expanded), (
            f"uvx call without an exact version: {call}"
        )
        assert "$(" not in expanded, f"unresolved Makefile variable in: {call}"


def test_make_test_release_tools_enforces_full_line_and_branch_coverage() -> None:
    # AC-41 (static half): the CI-enforced half is the coverage report of the real run.
    command = " ".join(_recipe(_makefile_text(), "test-release-tools"))
    tokens = command.split()
    assert command.startswith("uv run --locked pytest")
    assert {"--cov-branch", "--cov-fail-under=100", "--cov-precision=2"} <= set(tokens)
    covered = [token.removeprefix("--cov=") for token in tokens if token.startswith("--cov=")]
    test_files = [token for token in tokens if token.startswith("tests/unit/test_")]
    expected_modules = [Path(name).stem.removeprefix("test_") for name in test_files if "release_workflows" not in name]
    assert covered == expected_modules, "--cov modules must match the release tool test files, in the same order"
    assert covered == list(RELEASE_TOOL_MODULES), "all four release tool modules, in the order the spec names them"
    assert test_files[-1] == "tests/unit/test_release_workflows.py"
    for module in covered:
        assert (REPO_ROOT / "tools" / f"{module}.py").is_file(), f"tools/{module}.py is missing"


# ===========================================================================
# #33: the sharded test gate (pytest-xdist, worker flags, one coverage file per target)
# ===========================================================================


def test_the_dev_group_holds_pytest_xdist() -> None:
    assert "pytest-xdist>=3.8.0" in _pyproject()["dependency-groups"]["dev"]


def test_the_pytest_ini_section_has_no_addopts_so_a_bare_pytest_stays_serial() -> None:
    assert "addopts" not in _pyproject()["tool"]["pytest"]["ini_options"]


# The recipes `make validate` runs concurrently and `test-unit` must not each rewrite a stale uv.lock.
LOCKED_RECIPE_TARGETS = (*VALIDATE_PREREQUISITES, "test-unit")


@pytest.mark.parametrize("target", LOCKED_RECIPE_TARGETS)
def test_every_uv_run_of_the_gate_recipes_and_of_test_unit_is_locked(target: str) -> None:
    runs = _commands(_recipe(_makefile_text(), target), r"(?<![\w-])uv\s+run\b")
    offenders = [cmd for cmd in runs if "--locked" not in cmd.split()]
    assert not offenders, f"make {target}: uv run must carry --locked: {offenders}"


def test_the_locked_recipe_list_is_read_from_the_validate_line() -> None:
    assert LOCKED_RECIPE_TARGETS[:-1] == tuple(_prerequisites(_makefile_text(), "validate"))


def test_make_test_coverage_combine_is_declared_and_described() -> None:
    assert "test-coverage-combine" in _phony_targets(_makefile_text())
    assert _help_lines(_makefile_text()).get("test-coverage-combine") == (
        "Combine the coverage files of the SHARD runs of test-coverage and enforce the 98% floor"
    )


def test_make_test_coverage_combine_combines_the_shard_files_and_enforces_the_floor() -> None:
    recipe = [_strip_recipe_prefix(line) for line in _recipe(_makefile_text(), "test-coverage-combine")]
    assert recipe == [
        "uv run --locked coverage combine --data-file=.coverage.main .coverage.shard.*",
        "uv run --locked coverage report --data-file=.coverage.main --fail-under=98 --precision=2",
    ]


# ===========================================================================
# The agent sandbox proof: `make install-sandbox-runtime` and the folder it installs into
# ===========================================================================

# The arguments npm gets, in order: the package comes last, at the version the constant pins.
NPM_INSTALL_FLAGS = (
    "install",
    "--no-save",
    "--ignore-scripts",
    "--no-audit",
    "--no-fund",
    "--prefix",
    SANDBOX_RUNTIME_DIR,
)
SANDBOX_RUNTIME_RECIPE_SNIPPETS = (
    "--ignore-scripts",
    f"--prefix {SANDBOX_RUNTIME_DIR}",
    f"read_constant.py {SANDBOX_RUNTIME_VERSION_CONSTANT}",
    "|| exit 1",
)


def _sandbox_runtime_recipe() -> str:
    return " ".join(_strip_recipe_prefix(line) for line in _recipe(_makefile_text(), SANDBOX_RUNTIME_TARGET))


def _tool_folder(tmp_path: Path, tools: dict[str, str | Path]) -> Path:
    """A folder that holds only the named tools: a string is the body of a shell script, a path is linked."""
    folder = tmp_path / "bin"
    folder.mkdir()
    for name, content in tools.items():
        tool = folder / name
        if isinstance(content, Path):
            tool.symlink_to(content)
        else:
            tool.write_text(f"#!/bin/sh\n{content}\n", encoding="utf-8")
            tool.chmod(0o755)
    return folder


def _make_install_sandbox_runtime(folder: Path, *make_arguments: str) -> subprocess.CompletedProcess[str]:
    """Run the target with ``folder`` as the whole ``PATH``, so only the tools placed there exist.

    *make_arguments* go to ``make`` before the target, for example a variable given on the command line.
    """
    make = shutil.which("make")
    assert make, "make is not on PATH"
    return _run_command(
        [make, "--no-print-directory", *make_arguments, SANDBOX_RUNTIME_TARGET],
        env={**_make_env(), "PATH": str(folder)},
    )


def _recording_npm(record: Path) -> str:
    return f'printf "%s\\n" "$@" > "{record}"'


def test_makefile_declares_the_sandbox_runtime_target_in_phony() -> None:
    assert SANDBOX_RUNTIME_TARGET in _phony_targets(_makefile_text()), f".PHONY must list {SANDBOX_RUNTIME_TARGET}"


def test_makefile_describes_the_sandbox_runtime_target_in_a_help_line() -> None:
    assert _help_lines(_makefile_text()).get(SANDBOX_RUNTIME_TARGET), f"no `## {SANDBOX_RUNTIME_TARGET}:` help line"


@pytest.mark.parametrize("snippet", SANDBOX_RUNTIME_RECIPE_SNIPPETS)
def test_the_sandbox_runtime_recipe_holds(snippet: str) -> None:
    assert snippet in _sandbox_runtime_recipe()


def test_the_sandbox_runtime_recipe_reads_the_version_with_a_locked_uv_run() -> None:
    runs = _commands(_recipe(_makefile_text(), SANDBOX_RUNTIME_TARGET), r"(?<![\w-])uv\s+run\b")
    assert runs, "the recipe reads the version without uv run"
    assert all("--locked" in cmd.split() for cmd in runs), runs


def test_makefile_holds_no_sandbox_runtime_version_literal() -> None:
    version = _string_constant(CONSTANTS_REL, SANDBOX_RUNTIME_VERSION_CONSTANT)
    assert version not in _makefile_text(), "the Makefile must not copy the sandbox runtime version"
    assert not SEMVER.search(_sandbox_runtime_recipe())


def test_gitignore_ignores_the_sandbox_runtime_folder() -> None:
    lines = [line.strip() for line in _read_text(".gitignore").splitlines()]
    assert f"{SANDBOX_RUNTIME_DIR}/" in lines


@pytest.mark.functional
def test_make_install_sandbox_runtime_gives_npm_the_pinned_package_and_the_safe_flags(tmp_path: Path) -> None:
    record = tmp_path / "npm-arguments"
    uv = shutil.which("uv")
    assert uv, "uv is not on PATH"
    folder = _tool_folder(tmp_path, {"node": "exit 0", "npm": _recording_npm(record), "uv": Path(uv)})
    result = _make_install_sandbox_runtime(folder)
    assert result.returncode == 0, result.stdout + result.stderr
    version = _string_constant(CONSTANTS_REL, SANDBOX_RUNTIME_VERSION_CONSTANT)
    assert record.read_text(encoding="utf-8").splitlines() == [
        *NPM_INSTALL_FLAGS,
        f"{SANDBOX_RUNTIME_PACKAGE}@{version}",
    ]


@pytest.mark.functional
def test_make_install_sandbox_runtime_stops_when_the_version_cannot_be_read_even_without_errexit(
    tmp_path: Path,
) -> None:
    """GNU make 3.81 (macOS) does not read ``.SHELLFLAGS``, so its shell runs with ``-c`` alone: no ``-e``, and a failed
    command substitution in the first statement would not stop the recipe, so ``npm`` would run with an empty version.
    ``.SHELLFLAGS=-c`` on the command line is the same shell."""
    record = tmp_path / "npm-arguments"
    failing_uv = "echo 'uv failed on purpose' >&2\nexit 1"
    folder = _tool_folder(tmp_path, {"node": "exit 0", "npm": _recording_npm(record), "uv": failing_uv})
    result = _make_install_sandbox_runtime(folder, ".SHELLFLAGS=-c")
    assert result.returncode != 0
    assert "uv failed on purpose" in result.stderr, result.stderr
    assert not record.exists(), f"npm ran with {record.read_text(encoding='utf-8')!r}"


@pytest.mark.functional
def test_make_install_sandbox_runtime_stops_with_the_reason_when_node_is_missing_and_never_calls_npm(
    tmp_path: Path,
) -> None:
    record = tmp_path / "npm-arguments"
    result = _make_install_sandbox_runtime(_tool_folder(tmp_path, {"npm": _recording_npm(record)}))
    assert result.returncode != 0
    assert "node is not on PATH" in result.stderr, result.stderr
    assert not record.exists()


@pytest.mark.functional
def test_make_install_sandbox_runtime_stops_with_the_reason_when_npm_is_missing(tmp_path: Path) -> None:
    result = _make_install_sandbox_runtime(_tool_folder(tmp_path, {"node": "exit 0"}))
    assert result.returncode != 0
    assert "npm is not on PATH" in result.stderr, result.stderr


@pytest.mark.functional
def test_make_install_sandbox_runtime_fails_and_shows_the_reason_when_the_install_fails(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    assert uv, "uv is not on PATH"
    failing_npm = 'echo "the install failed for a reason of its own" >&2\nexit 7'
    folder = _tool_folder(tmp_path, {"node": "exit 0", "npm": failing_npm, "uv": Path(uv)})
    result = _make_install_sandbox_runtime(folder)
    assert result.returncode != 0
    assert "the install failed for a reason of its own" in result.stderr, result.stderr


# The recipes must read on GNU make 3.81 (macOS) and 4.3 (CI) as well as on GNU make 4.4.
# Neither older make can run here, so the constructs they lack are pinned out of the file.
BANNED_MAKE_CONSTRUCTS = {
    ".ONESHELL": r"^\.ONESHELL\b",
    ".WAIT": r"\.WAIT\b",
    "a grouped target (&:)": r"&:",
    "$(file": r"\$\(file\b",
    "$(let": r"\$\(let\b",
    "$(intcmp": r"\$\(intcmp\b",
    "::=": r"::=",
    "a != assignment": r"^(?:override\s+|export\s+)?[A-Za-z_][\w.-]*\s*!=",
}
OUTPUT_SYNC_GUARD = "ifneq ($(filter output-sync,$(.FEATURES)),)"
OUTPUT_SYNC_USE = re.compile(r"--output-sync|(?<![\w-])-O(?![\w-])")


@pytest.mark.parametrize("construct", list(BANNED_MAKE_CONSTRUCTS))
def test_the_makefile_uses_no_construct_that_make_3_81_or_4_3_lacks(construct: str) -> None:
    pattern = re.compile(BANNED_MAKE_CONSTRUCTS[construct])
    offenders = [line for line in _makefile_text().splitlines() if pattern.search(line)]
    assert not offenders, f"the Makefile uses {construct}: {offenders}"


def test_the_makefile_has_exactly_one_shellflags_line() -> None:
    lines = [line for line in _makefile_text().splitlines() if line.startswith(".SHELLFLAGS")]
    assert lines == [".SHELLFLAGS := -euo pipefail -c"]


def test_output_sync_is_used_only_inside_the_features_guard() -> None:
    guarded: list[bool] = []
    unguarded: list[str] = []
    for line in _makefile_text().splitlines():
        stripped = line.strip()
        if stripped.startswith(("ifdef", "ifndef", "ifeq", "ifneq")):
            guarded.append(stripped == OUTPUT_SYNC_GUARD)
        elif stripped == "endif":
            guarded.pop()
        elif OUTPUT_SYNC_USE.search(line) and not any(guarded):
            unguarded.append(line)
    assert not unguarded, f"output sync outside the .FEATURES guard: {unguarded}"
    assert any(OUTPUT_SYNC_USE.search(line) for line in _makefile_text().splitlines()), "no guarded output sync"


def test_output_sync_groups_the_output_by_target() -> None:
    assert "MAKEFLAGS += --output-sync=target" in _makefile_text().splitlines()


# Real git and real hooks stay on. The tokens are built from fragments so no file holds one.
_GIT = "GIT" + "_"
HOOK_BYPASS_TOKENS = (
    "--no" + "-verify",
    "core." + "hooksPath",
    _GIT + "CONFIG_",
    _GIT + "AUTHOR",
    _GIT + "COMMITTER",
)


@pytest.mark.parametrize("token", HOOK_BYPASS_TOKENS)
def test_the_makefile_never_switches_a_git_hook_off_or_chooses_an_identity(token: str) -> None:
    offenders = [line for line in _makefile_text().splitlines() if token in line]
    assert not offenders, f"the Makefile holds {token}: {offenders}"


# ===========================================================================
# AC-71: the supported Python versions are declared once, in pyproject.toml
# ===========================================================================


def test_python_classifiers_are_contiguous_and_cover_3_12_to_3_14() -> None:
    minors = _declared_minors()
    assert minors == list(range(minors[0], minors[-1] + 1)), f"3.N classifiers are not contiguous: {minors}"
    assert {12, 13, 14} <= set(minors)


def test_pyproject_keeps_the_license_and_python_3_only_classifiers() -> None:
    classifiers = _pyproject()["project"]["classifiers"]
    for expected in (
        "License :: OSI Approved :: Apache Software License",
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3 :: Only",
    ):
        assert expected in classifiers


def test_lowest_python_classifier_equals_the_requires_python_floor() -> None:
    requires = _pyproject()["project"]["requires-python"]
    floor = re.fullmatch(r">=3\.(?P<minor>\d+)", requires)
    assert floor, f"requires-python must be of the form >=3.N, got {requires!r}"
    assert int(floor["minor"]) == min(_declared_minors()) == 12


@pytest.mark.functional
def test_make_print_python_versions_prints_the_sorted_classifier_list_as_json() -> None:
    result = _make("-s", "print-python-versions")
    assert result.returncode == 0, result.stderr
    assert result.stdout == json.dumps(_declared_versions(), separators=(",", ":")) + "\n"


@pytest.mark.functional
def test_make_print_lowest_python_prints_the_first_declared_version() -> None:
    result = _make("-s", "print-lowest-python")
    assert result.returncode == 0, result.stderr
    assert result.stdout == _declared_versions()[0] + "\n"


# ===========================================================================
# Section 5.1 (PR A part), Section 5.7: pyproject parser options and yamllint config
# ===========================================================================


def test_commit_parser_options_match_section_5_1() -> None:
    options = _pyproject().get("tool", {}).get("semantic_release", {}).get("commit_parser_options")
    assert options == COMMIT_PARSER_OPTIONS, (
        f"[tool.semantic_release.commit_parser_options] is {options!r} (Section 5.1)"
    )


def test_yamllint_config_matches_section_5_7() -> None:
    assert _load_yaml(".github/yamllint.yml") == YAMLLINT_CONFIG


# ===========================================================================
# AC-40: make lint-workflows (actionlint and yamllint, pinned, run through uvx)
# ===========================================================================


def _actionlint_command() -> list[str]:
    text = _makefile_text()
    lines = [_strip_recipe_prefix(line) for line in _recipe(text, "lint-workflows") if "actionlint" in line]
    assert len(lines) == 1, "the lint-workflows recipe must hold exactly one actionlint command"
    expanded = _expand(lines[0], _make_variables(text))
    assert "$(" not in expanded, f"unresolved Makefile variable in: {expanded}"
    return shlex.split(expanded)


FIXTURE_HEADER = ["name: fixture", "on: push", "jobs:", "  probe:", "    runs-on: ubuntu-24.04", "    steps:"]
USE_OUTPUT = '      - run: echo "${{ steps.x.outputs.y }}"'
ACTIONLINT_FIXTURES = {
    "defined-step-output": (
        [*FIXTURE_HEADER, "      - id: x", '        run: echo "y=1" >> "$GITHUB_OUTPUT"', USE_OUTPUT],
        0,
    ),
    "undefined-step-output": ([*FIXTURE_HEADER, USE_OUTPUT], 1),
}


@pytest.mark.functional
@pytest.mark.parametrize("fixture", list(ACTIONLINT_FIXTURES))
def test_pinned_actionlint_rejects_an_undefined_step_output_and_accepts_a_defined_one(
    tmp_path: Path, fixture: str
) -> None:
    lines, expected_exit = ACTIONLINT_FIXTURES[fixture]
    workflow = tmp_path / ".github" / "workflows" / "fixture.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = _run_command([*_actionlint_command(), str(workflow)], cwd=tmp_path)
    output = result.stdout + result.stderr
    assert result.returncode == expected_exit, output
    if expected_exit:
        assert 'property "x" is not defined' in output, output


@pytest.mark.functional
def test_make_lint_workflows_passes_on_the_repository_workflows() -> None:
    result = _make("lint-workflows")
    assert result.returncode == 0, result.stdout + result.stderr


# ===========================================================================
# AC-45, AC-55: README rows, docs content, links and U+2014
# ===========================================================================


def test_readme_where_to_go_next_has_the_two_role_rows() -> None:
    section = _heading_section(_read_text("README.md"), "Where to go next")
    rows = [line for line in section.splitlines() if line.startswith("|")]
    releasing = [row for row in rows if README_RELEASING_ROW in row]
    secrets = [row for row in rows if README_SECRETS_ROW in row]
    assert len(releasing) == 1, f"README.md needs exactly one `{README_RELEASING_ROW}` row in Where to go next"
    assert len(secrets) == 1, f"README.md needs exactly one `{README_SECRETS_ROW}` row in Where to go next"
    assert releasing[0].rstrip().endswith("[docs/releasing.md](docs/releasing.md) |")
    assert secrets[0].rstrip().endswith("[docs/secret-scanning.md](docs/secret-scanning.md) |")


@pytest.mark.parametrize("target", ["check-title", "lint-workflows", "release-dry-run"])
def test_readme_make_targets_block_lists_the_new_targets(target: str) -> None:
    section = _heading_section(_read_text("README.md"), "Make targets")
    assert re.search(rf"^make {re.escape(target)}\s+# \S", section, re.MULTILINE), f"no `make {target}` line"


def test_readme_links_the_release_and_secret_scanning_docs() -> None:
    targets = _local_link_targets(REPO_ROOT / "README.md")
    assert "docs/releasing.md" in targets, "README.md does not link docs/releasing.md (AC-45)"
    assert "docs/secret-scanning.md" in targets, "README.md does not link docs/secret-scanning.md (AC-55)"


def test_releasing_doc_states_the_title_rule_once_with_the_type_to_bump_table() -> None:
    text = _read_text("docs/releasing.md")
    for commit_type in _pyproject()["tool"]["semantic_release"]["commit_parser_options"]["allowed_tags"]:
        assert f"`{commit_type}`" in text, f"docs/releasing.md does not show the type `{commit_type}`"
    assert "1.0.0" in text
    assert re.search(r"\bMAJOR\b", text), "the `!` warning must name the MAJOR version bump"
    assert re.search(r"pyproject\.toml[^\n]*authoritative|authoritative[^\n]*pyproject\.toml", text, re.IGNORECASE)


def test_releasing_doc_states_the_breaking_change_subject_rule_once_in_the_grammar() -> None:
    # E-TITLE-10: PSR reads a subject that starts with the phrase as a MAJOR bump whatever the type.
    text = _read_text("docs/releasing.md")
    grammar = _doc_section("docs/releasing.md", "The PR title rule", "Grammar")
    for phrase in ("`BREAKING CHANGE:`", "`BREAKING-CHANGE:`", "before the colon"):
        assert grammar.count(phrase) == 1, f"the Grammar section must state `{phrase}` exactly once"
    rule = next(line for line in grammar.splitlines() if "`BREAKING CHANGE:`" in line)
    assert rule.startswith("- "), "the rule is one bullet of the grammar list"
    assert "`!`" in rule, "the rule names the right way to mark a breaking change"
    assert text.count("`BREAKING CHANGE:`") == grammar.count("`BREAKING CHANGE:`"), "the rule is stated once"


def test_releasing_doc_lists_every_required_check_and_the_operator_steps() -> None:
    """The Required checks section names one `Tests (Python X.Y)` row per declared version.

    This guard keeps the docs in step with the classifiers: adding a ``3.N`` classifier to
    ``pyproject.toml`` makes this test fail until ``docs/releasing.md`` also lists the new
    ``Tests (Python 3.N)`` context, so a version change must update the docs in the same PR
    (Section 8, Section 5.4).
    """
    text = _read_text("docs/releasing.md")
    section = _heading_section(text, "Required checks")
    contexts = _required_contexts(_declared_versions())
    missing = [context for context in contexts if context not in section]
    assert not missing, f"the Required checks section does not list the contexts {missing}"
    assert "--locked" in section, "Required checks must say why every CI install is --locked"
    for step in ("G-1", "G-2", "G-3", "G-20"):
        assert re.search(rf"\b{step}\b", text), f"docs/releasing.md lacks operator step {step}"


# ---------------------------------------------------------------------------
# docs/releasing.md: PR B's share (merging, break-glass, App and rulesets, operator steps, troubleshooting)
# ---------------------------------------------------------------------------

RELEASING_DOC = "docs/releasing.md"
# Section 10.5: the operator steps docs/releasing.md carries after PR C, in the order the table lists them.
OPERATOR_STEPS = ("G-1", "G-2", "G-3", *(f"G-{number}" for number in range(4, 18)), "G-20", "G-21")
DOC_MESSAGE_IDS = (*(f"E-GATE-{number:02d}" for number in range(1, 16)), "W-GATE-01")
STEP_ROW = re.compile(r"^\|\s*(?P<step>G-\d+)\s*\|")
MESSAGE_ROW = re.compile(r"^\|\s*(?P<id>[EW]-GATE-\d+)\s*\|")
# A literal piece of a catalog template must be long enough to be a phrase, not a placeholder's neighbour.
TEMPLATE_FRAGMENT_MIN_LENGTH = 8
STALE_MERGE_GATE_PHRASES = (
    "planned merge gate",
    "Until it exists",
    "no gate exists yet",
    "no such workflow exists yet",
)


def _table_rows(section: str, pattern: re.Pattern[str]) -> dict[str, list[str]]:
    """The table rows of ``section`` whose first cell matches ``pattern``, by the id in that cell."""
    rows: dict[str, list[str]] = {}
    for line in section.splitlines():
        match = pattern.match(line)
        if match:
            rows.setdefault(match.group(1), []).append(line)
    return rows


def test_releasing_doc_and_title_tool_no_longer_call_the_merge_gate_planned_or_missing() -> None:
    # PR B makes those sentences false: the workflow and tools/release_ops.py exist once it merges.
    for rel in (RELEASING_DOC, "tools/conventional_title.py"):
        text = _read_text(rel)
        stale = [phrase for phrase in STALE_MERGE_GATE_PHRASES if phrase in text]
        assert not stale, f"{rel} still says {stale}"


def test_releasing_doc_says_the_merge_gate_ruleset_is_applied_after_this_pull_request_merges() -> None:
    # Nothing may claim the ruleset is in force: the operator applies it at G-13, after the workflow is on main.
    merging = _doc_section(RELEASING_DOC, "Merging into main")
    assert "G-13" in merging
    assert "main-merge-gate" in merging
    sentence = next(line for line in merging.splitlines() if "G-13" in line)
    assert re.search(r"\b(?:until|before|after|once)\b", sentence, re.IGNORECASE), (
        "the line that names G-13 must say when the ruleset starts to apply"
    )
    for rel in (RELEASING_DOC, "tools/conventional_title.py", "tools/release_ops.py", ".github/CODEOWNERS"):
        assert not re.search(r"main-merge-gate[^.\n]*\bis (?:active|in force)\b", _read_text(rel)), rel


def test_releasing_doc_documents_merging_through_the_gate() -> None:
    section = _doc_section(RELEASING_DOC, "Merging into main")
    for expected in (
        "gh workflow run merge-to-main.yml -f pr=",
        "-f dry_run=true",
        "`dry_run`",
        "defaults to `false`",
        "dry run: would merge PR #",
        "Merged by the merge-to-main workflow: <run url>",
        "::error::E-GATE-06",
        "main-writer",
    ):
        assert expected in section, f"`Merging into main` lacks `{expected}`"


def test_releasing_doc_documents_break_glass_with_its_periodic_check() -> None:
    section = _doc_section(RELEASING_DOC, "Break-glass")
    for expected in (
        "main-merge-gate",
        "Disabled",
        "Active",
        "Squash and merge",
        "gh api repos/matthew-dresden/devbench/rulesets --jq '.[] | {name, enforcement}'",
    ):
        assert expected in section, f"`Break-glass` lacks `{expected}`"
    # The release workflow runs on the push of the hand-made merge as it does for every merge to main (Section 7.5, S7).
    assert "(#the-release)" in section
    assert "W-PUB-01" in section


def test_releasing_doc_lists_every_operator_step_once_in_order() -> None:
    rows = _table_rows(_doc_section(RELEASING_DOC, "Required checks", "Operator steps"), STEP_ROW)
    assert list(rows) == list(OPERATOR_STEPS)
    assert [step for step, lines in rows.items() if len(lines) != 1] == []


@pytest.mark.parametrize(
    ("step", "expected"),
    [
        ("G-4", ("Only on this account", "(#the-release-app-and-the-rulesets)")),
        ("G-6", ("matthew-dresden/devbench",)),
        ("G-7", ("`release`", "`main`")),
        ("G-8", ("gh secret set RELEASE_APP_PRIVATE_KEY --env release --repo matthew-dresden/devbench < <pem-path>",)),
        (
            "G-8",
            ("gh variable set RELEASE_APP_CLIENT_ID --env release --repo matthew-dresden/devbench --body <client-id>",),
        ),
        ("G-9", ("bypass_mode: always",)),
        ("G-10", ("release-tags",)),
        ("G-11", ("Squash and merge", "clear the description")),
        ("G-12", ("gh workflow run merge-to-main.yml -f pr=<any open PR into main> -f dry_run=true",)),
        ("G-13", ("main-merge-gate",)),
        (
            "G-14",
            ("Merging is blocked", "Cannot update this protected ref", "the base branch policy prohibits the merge"),
        ),
        ("G-15", ("main-protection", "main-merge-gate", "release-tags")),
        ("G-16", ("gh workflow run release.yml", "dry run")),
        ("G-17", ("gh release create 0.6.0 --verify-tag --title 0.6.0 --generate-notes --notes-start-tag 0.5.0",)),
        ("G-21", ("Tests (Python X.Y)", "W-GATE-01")),
    ],
)
def test_releasing_doc_operator_step_rows_carry_the_documented_commands_and_checks(
    step: str, expected: tuple[str, ...]
) -> None:
    rows = _table_rows(_doc_section(RELEASING_DOC, "Required checks", "Operator steps"), STEP_ROW)
    (row,) = rows[step]
    for text in expected:
        assert text in row, f"{step} lacks `{text}`"


def test_releasing_doc_describes_the_release_app_environment_and_the_three_rulesets() -> None:
    section = _doc_section(RELEASING_DOC, "The release App and the rulesets")
    for expected in (
        "devbench-release",
        "RELEASE_APP_PRIVATE_KEY",
        "RELEASE_APP_CLIENT_ID",
        "`release`",
        "Contents",
        "Pull requests",
        "Workflows",
        "Checks",
        "Metadata",
        "main-protection",
        "main-merge-gate",
        "release-tags",
        "15368",
    ):
        assert expected in section, f"`The release App and the rulesets` lacks `{expected}`"


def test_releasing_doc_troubleshooting_covers_every_message_once_with_the_text_the_tool_prints() -> None:
    rows = _table_rows(_doc_section(RELEASING_DOC, "Troubleshooting by message id"), MESSAGE_ROW)
    assert list(rows) == list(DOC_MESSAGE_IDS)
    assert [message for message, lines in rows.items() if len(lines) != 1] == []
    catalog = {entry.gate_id: entry for entry in vars(release_ops).values() if isinstance(entry, release_ops.Entry)}
    assert set(DOC_MESSAGE_IDS) <= set(catalog)
    for message_id in DOC_MESSAGE_IDS:
        (row,) = rows[message_id]
        fragments = [
            fragment.strip()
            for fragment in re.split(r"\{[a-z0-9_]+\}", catalog[message_id].template)
            if len(fragment.strip()) >= TEMPLATE_FRAGMENT_MIN_LENGTH
        ]
        assert fragments, f"{message_id}: no phrase of its template to look for"
        for fragment in fragments:
            assert fragment in row, f"{message_id}: the doc row lacks `{fragment}`"


def test_releasing_doc_troubleshooting_states_the_exit_codes_that_need_care() -> None:
    section = _doc_section(RELEASING_DOC, "Troubleshooting by message id")
    intro = section.split("| ID |", 1)[0]
    assert "job summary that cannot be written" in intro
    assert "do not dispatch again" in intro
    assert "times out" in intro
    assert "`HTTP 0`" in intro
    assert "check the pull request before you dispatch again" in intro


def test_releasing_doc_e_gate_15_row_separates_the_unreadable_file_from_a_failed_read() -> None:
    rows = _table_rows(_doc_section(RELEASING_DOC, "Troubleshooting by message id"), MESSAGE_ROW)
    (row,) = rows["E-GATE-15"]
    assert "A 404" in row
    assert "base64" in row
    assert "valid TOML" in row
    assert "Any other HTTP failure while reading the file gives E-GATE-14 and exits 4" in row


def test_releasing_doc_has_the_dependabot_paragraph_under_the_action_pins() -> None:
    section = _doc_section(RELEASING_DOC, TOOLCHAIN_PINS_HEADING, "GitHub Actions")
    for expected in ("Dependabot", "ci(deps):", "merge-to-main", "releases nothing", "GitHub Actions only"):
        assert expected in section, f"`GitHub Actions` lacks `{expected}`"


def test_releasing_doc_has_the_toolchain_pins_section() -> None:
    section = _heading_section(_read_text("docs/releasing.md"), "Toolchain pins")
    assert "build: bump uv to" in section
    assert "uv self update" in section
    assert "docs/secret-scanning.md" in _local_link_targets(REPO_ROOT / "docs" / "releasing.md")


@pytest.mark.parametrize(("doc", "heading"), UV_PREREQUISITE_PLACES, ids=[doc for doc, _ in UV_PREREQUISITE_PLACES])
def test_prerequisites_say_uv_must_be_exactly_the_pinned_version_and_link_the_toolchain_pins(
    doc: str, heading: str
) -> None:
    # D17: the version comes from pyproject.toml; the docs state it once and link the install instructions.
    version = _pinned_uv_version()
    text = _read_text(doc)
    section = _heading_section(text, heading)
    assert f"exactly `{version}`" in section, (
        f"{doc} `{heading}` must say that uv is exactly `{version}` (pyproject.toml [tool.uv] required-version)"
    )
    stated = re.findall(rf"(?<![\d.]){re.escape(version)}(?!\.?\d)", text)
    assert len(stated) == 1, f"{doc} states the pinned version {len(stated)} times; state it once and link it (DRY)"
    _assert_links_to_heading(doc, section, TOOLCHAIN_PINS_DOC, TOOLCHAIN_PINS_HEADING)


def test_readme_try_it_now_tells_devcontainer_users_to_pin_uv_the_same_way() -> None:
    section = _heading_section(_read_text("README.md"), "Try it now")
    assert "devcontainer" in section, "README.md `Try it now` must tell devcontainer users to pin uv the same way (D17)"


@pytest.mark.parametrize("heading", README_SECTIONS_THAT_RUN_UV)
def test_readme_sections_that_run_uv_point_back_to_the_exact_uv_prerequisite(heading: str) -> None:
    section = _heading_section(_read_text("README.md"), heading)
    _assert_links_to_heading("README.md", section, "README.md", "Try it now")


def test_zero_to_ready_uv_row_is_exactly_the_pinned_version_not_a_minimum() -> None:
    version = _pinned_uv_version()
    section = _heading_section(_read_text("docs/zero-to-ready.md"), "Prerequisites")
    rows = [line for line in section.splitlines() if re.match(r"^\|\s*uv\s*\|", line)]
    assert len(rows) == 1, f"docs/zero-to-ready.md needs one uv row in the Prerequisites table, found {len(rows)}"
    cells = [cell.strip() for cell in rows[0].strip().strip("|").split("|")]
    assert cells[1] == f"exactly `{version}`", f"the uv version cell must be exactly `{version}`, got {cells[1]!r}"


def test_zero_to_ready_no_longer_tells_readers_to_install_the_latest_uv() -> None:
    section = _heading_section(_read_text("docs/zero-to-ready.md"), "Prerequisites")
    assert "astral.sh/uv/install.sh" not in section, (
        "docs/zero-to-ready.md Prerequisites still gives the unversioned installer, which installs the latest uv (D17)"
    )


@pytest.mark.parametrize("snippet", list(DEVCONTAINER_RECIPES.values()), ids=list(DEVCONTAINER_RECIPES))
def test_releasing_doc_toolchain_pins_documents_pinning_uv_in_a_devcontainer(snippet: str) -> None:
    pins = _heading_section(_read_text(TOOLCHAIN_PINS_DOC), TOOLCHAIN_PINS_HEADING)
    section = _heading_section(pins, DEVCONTAINER_HEADING)
    assert snippet in section, f"{TOOLCHAIN_PINS_DOC} `{DEVCONTAINER_HEADING}` lacks the recipe text `{snippet}`"
    assert _pinned_uv_version() not in section, "the devcontainer recipe names the version as <X.Y.Z>, never the number"


@pytest.mark.parametrize(("doc", "heading"), UV_PREREQUISITE_PLACES, ids=[doc for doc, _ in UV_PREREQUISITE_PLACES])
def test_releasing_doc_uv_bump_paragraph_names_every_file_that_states_the_version(doc: str, heading: str) -> None:
    # D17 (amended): a uv bump edits the pin and the version each prerequisite place states, so the paragraph says so.
    assert doc in _uv_bump_paragraph(), (
        f"{TOOLCHAIN_PINS_DOC} must say that a uv bump also edits the version that `{doc}` ({heading}) states (D17)"
    )


def test_releasing_doc_uv_bump_paragraph_does_not_say_a_bump_changes_only_the_pin_line() -> None:
    assert UV_BUMP_CLAIMED_ONE_LINE not in _uv_bump_paragraph(), (
        f"{TOOLCHAIN_PINS_DOC} says a uv bump `{UV_BUMP_CLAIMED_ONE_LINE}`, "
        "but it also edits the docs that name the version"
    )


@pytest.mark.parametrize(("doc", "statement"), UV_PIN_STATEMENTS.items(), ids=list(UV_PIN_STATEMENTS))
def test_uv_pin_statements_name_the_commands_the_pin_stops(doc: str, statement: Callable[[], str]) -> None:
    # D17 (amended): uv enforces required-version for `uv run`, `uv sync` and `uv lock`, not for `uvx` or `uv self`.
    assert UV_PIN_REFUSAL in statement(), f"{doc} must say that {UV_PIN_REFUSAL} under any other uv version"


@pytest.mark.parametrize(("doc", "whole_text"), UV_PIN_WHOLE_TEXTS.items(), ids=list(UV_PIN_WHOLE_TEXTS))
@pytest.mark.parametrize("overstatement", UV_PIN_OVERSTATEMENTS.values(), ids=list(UV_PIN_OVERSTATEMENTS))
def test_uv_pin_is_never_said_to_stop_every_make_target(
    doc: str, whole_text: Callable[[], str], overstatement: re.Pattern[str]
) -> None:
    # `make lint-workflows` runs only `uvx`, which ignores the pin, so it is not stopped by a wrong uv version.
    found = overstatement.search(whole_text())
    assert found is None, f"{doc} overstates what the uv pin stops: `{found and found.group(0)}`"


def test_every_required_context_is_produced_by_a_workflow_job() -> None:
    produced: set[str] = set()
    for name in PR_A_WORKFLOWS:
        for job in _jobs(_workflow(name)).values():
            title = str(job["name"])
            if "${{ matrix.python }}" in title:
                produced.update(title.replace("${{ matrix.python }}", version) for version in _declared_versions())
            else:
                produced.add(title)
    contexts = set(_required_contexts(_declared_versions()))
    assert len(contexts) == len(STATIC_REQUIRED_CONTEXTS) + len(_declared_versions()), "contexts must be distinct"
    assert contexts <= produced, f"required contexts no job produces: {sorted(contexts - produced)}"


def test_required_contexts_follow_the_declared_versions_without_other_literals(tmp_path: Path) -> None:
    # Supporting Python 3.15 means adding one classifier: the derived contexts must follow it.
    probe = tmp_path / "pyproject.toml"
    newest = f"Programming Language :: Python :: 3.{_declared_minors()[-1]}"
    added = f"Programming Language :: Python :: 3.{_declared_minors()[-1] + 1}"
    text = _read_text("pyproject.toml")
    assert text.count(f'"{newest}",') == 1, "the newest 3.N classifier is on its own line"
    probe.write_text(text.replace(f'"{newest}",', f'"{newest}",\n    "{added}",'), encoding="utf-8")
    versions = _versions_from_pyproject(tomllib.loads(probe.read_text(encoding="utf-8")))
    contexts = _required_contexts(versions)
    assert versions == [*_declared_versions(), added.rsplit(" ", 1)[1]]
    assert len(contexts) == len(STATIC_REQUIRED_CONTEXTS) + len(_declared_versions()) + 1
    assert contexts[-1] == f"Tests (Python {versions[-1]})"
    assert contexts[: len(STATIC_REQUIRED_CONTEXTS)] == list(STATIC_REQUIRED_CONTEXTS)


def test_secret_scanning_doc_names_the_four_layers_and_the_hook_caveat() -> None:
    text = _read_text("docs/secret-scanning.md")
    lowered = text.lower()
    for layer in ("in-process", "Secret scan (gitleaks)", "push protection", "pre-commit", "pre-push"):
        assert layer.lower() in lowered, f"docs/secret-scanning.md does not name the layer `{layer}`"
    assert "contributor convenience" in lowered
    assert "not the guarantee" in lowered


def test_secret_scanning_doc_gives_the_pin_rule_bump_procedure_and_finding_handling() -> None:
    text = _read_text("docs/secret-scanning.md")
    for expected in (
        "make install-hooks",
        ".gitleaksignore",
        "GITLEAKS_VERSION",
        "GITLEAKS_COMMIT",
        "build: bump gitleaks to",
        "G-18",
        "G-19",
        "rotate",
    ):
        assert expected in text, f"docs/secret-scanning.md lacks `{expected}`"


@pytest.mark.parametrize("doc", ["docs/releasing.md", "docs/secret-scanning.md"])
def test_new_docs_have_no_broken_local_links_and_hold_no_makefile_pin_values(doc: str) -> None:
    text = _read_text(doc)
    broken = [target for target in _local_link_targets(REPO_ROOT / doc) if not (REPO_ROOT / target).exists()]
    assert not broken, f"{doc} links to files that do not exist: {broken}"
    variables = _make_variables(_makefile_text())
    for name in ("ACTIONLINT_PY_VERSION", "YAMLLINT_VERSION"):
        assert variables[name] not in text, f"{doc} copies {name}; docs name the variable, not the number (Section 8)"


@pytest.mark.parametrize("rel", [*PR_A_ADDED_FILES, *PR_B_ADDED_FILES, *PR_C_ADDED_FILES])
def test_files_added_by_prs_a_b_and_c_exist_and_contain_no_em_dash(rel: str) -> None:
    assert EM_DASH not in _read_text(rel), f"{rel} contains U+2014 (AC-45)"


@pytest.mark.parametrize(
    "rel",
    list(dict.fromkeys([*PR_A_MODIFIED_FILES, *PR_B_MODIFIED_FILES, *PR_C_MODIFIED_FILES, *PR_D_MODIFIED_FILES])),
)
def test_modified_files_gain_no_em_dash_lines(rel: str) -> None:
    # AC-45: the pre-existing U+2014 lines (pyproject.toml has 15, CHANGELOG.md has 2) stay, and none is added.
    lines = [line for line in _read_text(rel).splitlines() if EM_DASH in line]
    allowed = PRE_EXISTING_EM_DASH_LINES.get(rel, 0)
    assert len(lines) <= allowed, f"{rel} has {len(lines)} lines with U+2014, at most {allowed} pre-exist (AC-45)"


# ===========================================================================
# AC-75, AC-76, AC-77: the EC2 removal (PR R) stays removed
# ===========================================================================


def test_the_forty_deleted_paths_stay_absent() -> None:
    assert len(DELETED_PATHS) == len(set(DELETED_PATHS)) == 40
    present = [rel for rel in DELETED_PATHS if (REPO_ROOT / rel).exists()]
    assert not present, f"paths deleted by PR R reappeared (AC-75): {present}"


@pytest.mark.parametrize("token", ["ec2-", "INFRA_DIR", "EC2_", "_require_owner", "_require_leaf"])
def test_makefile_holds_no_ec2_remnant(token: str) -> None:
    offenders = [line for line in _makefile_text().splitlines() if token in line]
    assert not offenders, f"the Makefile mentions {token} (AC-76): {offenders}"


@pytest.mark.functional
def test_make_help_lists_no_ec2_target() -> None:
    result = _make("-s", "help")
    assert result.returncode == 0, result.stderr
    assert not [line for line in result.stdout.splitlines() if "ec2" in line.lower()]


def test_readme_has_no_remote_ec2_entry_or_section() -> None:
    text = _read_text("README.md")
    assert "remote ec2 dev environments" not in text.lower()
    assert "#remote-ec2-dev-environments" not in text


def test_no_markdown_file_links_to_the_deleted_ec2_docs_or_infra() -> None:
    offenders = []
    for markdown in _markdown_files():
        for target in _local_link_targets(markdown):
            if target in DELETED_DOCS or target == "infra" or target.startswith("infra/"):
                offenders.append(f"{markdown.relative_to(REPO_ROOT)} -> {target}")
    assert not offenders, f"links to removed EC2 files (AC-77): {offenders}"


def test_gitignore_has_none_of_the_removed_ec2_lines() -> None:
    lines = [line.strip() for line in _read_text(".gitignore").splitlines()]
    assert [line for line in REMOVED_GITIGNORE_LINES if line in lines] == []
    assert not [line for line in lines if re.search(r"ec2|terraform|terragrunt|infra/", line, re.IGNORECASE)]


# ===========================================================================
# make started by these tests, inside and outside a make recipe
# ===========================================================================

# `make test-unit`, `make test-coverage` and `make test-release-tools` run pytest inside a recipe,
# so each make these tests start is a sub-make of the one running them unless the variables a
# parent make hands down are dropped: a sub-make prints `make[1]: Entering directory` and
# `Leaving directory` lines around the recipe output, and an exact comparison of stdout reads them.
MAKE_RECIPE_FLAGS = {"short-flag": "w", "long-flag": "--print-directory"}
MAKE_DIRECTORY_MESSAGE = re.compile(r"^make(?:\[\d+\])?: (?:Entering|Leaving) directory ")


@pytest.fixture(params=list(MAKE_RECIPE_FLAGS.values()), ids=list(MAKE_RECIPE_FLAGS))
def inside_a_make_recipe(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Give this process the make state a recipe passes to its children.

    ``MAKELEVEL`` says one make is already running and ``MAKEFLAGS`` carries the directory flag,
    so a make started from here would print the directory lines if it inherited them.
    """
    monkeypatch.setenv("MAKELEVEL", "1")
    monkeypatch.setenv("MAKEFLAGS", request.param)


@pytest.mark.parametrize("name", MAKE_OWNED_VARIABLES)
def test_make_env_drops_every_variable_make_owns(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(name, "leaked-from-the-running-make")
    leaked = sorted(key for key in _make_env() if key in MAKE_OWNED_VARIABLES)
    assert leaked == [], f"_make_env() kept {leaked} while {name} was set"


def test_make_helper_starts_make_without_directory_messages_from_the_scrubbed_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[tuple[list[str], dict[str, str] | None]] = []

    def record(
        argv: list[str], *, cwd: Path = REPO_ROOT, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        started.append((argv, env))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(sys.modules[__name__], "_run_command", record)
    monkeypatch.setenv("MAKEFLAGS", "w")
    _make("lint-workflows")
    assert [argv for argv, _ in started] == [["make", "--no-print-directory", "lint-workflows"]]
    # The environment holds the operator's secrets, so a failure must not print it.
    scrubbed = [env == _make_env() for _, env in started]
    assert scrubbed == [True], "make was not started with the environment _make_env() builds"


@pytest.mark.functional
@pytest.mark.usefixtures("inside_a_make_recipe")
def test_make_help_output_holds_no_directory_message_inside_a_make_recipe() -> None:
    # The no-ec2 help check reads every help line, so it would depend on the checkout path
    # if a directory line were among them; no line may be one.
    result = _make("-s", "help")
    assert result.returncode == 0, result.stderr
    assert [line for line in result.stdout.splitlines() if MAKE_DIRECTORY_MESSAGE.match(line)] == []


# The existing tests that compare what make prints; each must answer the same inside a recipe.
MAKE_STDOUT_TESTS = [
    test_make_print_gitleaks_version_prints_the_constant,
    test_make_check_title_reads_a_title_given_in_the_environment,
    test_make_print_python_versions_prints_the_sorted_classifier_list_as_json,
    test_make_print_lowest_python_prints_the_first_declared_version,
    test_make_help_lists_every_new_target,
    test_make_help_lists_no_ec2_target,
]


@pytest.mark.functional
@pytest.mark.usefixtures("inside_a_make_recipe")
@pytest.mark.parametrize("scenario", MAKE_STDOUT_TESTS, ids=lambda scenario: scenario.__name__)
def test_make_scenarios_answer_the_same_inside_a_make_recipe(scenario: Callable[[], None]) -> None:
    scenario()


# ===========================================================================
# PR C, AC-26 (and AC-43, AC-56, AC-61, AC-62 for it): .github/workflows/release.yml (Section 4.4)
# ===========================================================================

APP_TOKEN = "${{ steps.app.outputs.token }}"
RELEASE_DRY_RUN_EXPRESSION = "${{ github.event_name == 'workflow_dispatch' && inputs.dry_run && '1' || '' }}"
# Section 4.4: the token step asks for contents write and nothing else (actionlint does not check these inputs).
RELEASE_APP_TOKEN_INPUTS = {
    "client-id": "${{ vars.RELEASE_APP_CLIENT_ID }}",
    "private-key": "${{ secrets.RELEASE_APP_PRIVATE_KEY }}",
    "permission-contents": "write",
}
# Section 4.4 and 6.4: the actions by commit SHA and release comment. checkout and the token action share the pins of
# merge-to-main.yml; never move a pin without the spec.
RELEASE_WORKFLOW_PINS = {
    **MERGE_WORKFLOW_PINS,
    "astral-sh/setup-uv": ("36300bab3f61b84e19f32b6bd26b7897f3c7e951", "v10.4.2"),
}
TOKEN_STEP = "Mint the release App token"
CHECKOUT_STEP = "Check out the tip of main"
BOT_STEP = "Use the App's bot identity"
START_STEP = "Record the starting commit"
COMPUTE_STEP = "Compute the version, update files, commit and tag locally"
PUBLISH_STEP = "Push atomically and ensure the GitHub release"
# The setup-uv step has no name (None).
RELEASE_STEP_NAMES = [TOKEN_STEP, CHECKOUT_STEP, None, BOT_STEP, START_STEP, COMPUTE_STEP, PUBLISH_STEP]
RELEASE_BOT_ENV = {"GH_TOKEN": APP_TOKEN, "APP_SLUG": "${{ steps.app.outputs.app-slug }}"}
RELEASE_START_SCRIPT = 'echo "sha=$(git rev-parse HEAD)" >> "$GITHUB_OUTPUT"'
RELEASE_COMPUTE_SCRIPT = 'if [ -n "$DRY_RUN" ]; then make release-dry-run; else make release-version; fi'
RELEASE_PUBLISH_ENV = {"GH_TOKEN": APP_TOKEN, "BEFORE": "${{ steps.start.outputs.sha }}"}
RELEASE_PUBLISH_SCRIPT = (
    'args=(publish --repo "$GITHUB_REPOSITORY" --before "$BEFORE") '
    'if [ -n "$DRY_RUN" ]; then args+=(--dry-run); fi python3 tools/release_ops.py "${args[@]}"'
)


def _release_job() -> dict[str, Any]:
    jobs = _jobs(_workflow(RELEASE_WORKFLOW))
    assert list(jobs) == ["release"], f"{RELEASE_WORKFLOW} must hold the one job `release`, got {list(jobs)}"
    return jobs["release"]


def _release_step(name: str) -> dict[str, Any]:
    steps = [step for step in _steps(_release_job()) if step.get("name") == name]
    assert len(steps) == 1, f"{RELEASE_WORKFLOW} needs exactly one step named {name!r}, found {len(steps)}"
    return steps[0]


def test_ac26_the_release_workflow_runs_on_pushes_to_main_and_manual_dispatch_and_is_named_release() -> None:
    doc = _workflow(RELEASE_WORKFLOW)
    assert set(_triggers(doc)) == {"push", "workflow_dispatch"}
    assert doc["name"] == "Release"


def test_ac26_a_manual_dispatch_is_a_dry_run_unless_told_otherwise() -> None:
    inputs = _triggers(_workflow(RELEASE_WORKFLOW))["workflow_dispatch"]["inputs"]
    assert inputs["dry_run"]["default"] is True
    assert inputs["dry_run"]["type"] == "boolean"


def test_ac26_the_release_workflow_reads_the_repository_and_serialises_with_the_other_main_writers() -> None:
    doc = _workflow(RELEASE_WORKFLOW)
    assert doc["permissions"] == {"contents": "read"}
    assert doc["concurrency"] == {"group": "main-writer", "cancel-in-progress": False}


def test_ac26_the_release_job_runs_in_the_release_environment_and_only_a_dispatch_can_make_a_dry_run() -> None:
    job = _release_job()
    assert job["name"] == "Release"
    assert job["environment"] == "release"
    assert job["runs-on"] == "ubuntu-24.04"
    assert job["timeout-minutes"] == 15
    assert {key: _squash(value) for key, value in job["env"].items()} == {"DRY_RUN": RELEASE_DRY_RUN_EXPRESSION}
    assert "permissions" not in job, "the job must not widen the workflow's read-only permissions"
    assert "if" not in job, "every push to main runs the job"


def test_the_release_job_has_the_documented_steps_in_the_documented_order() -> None:
    assert [step.get("name") for step in _steps(_release_job())] == RELEASE_STEP_NAMES


def test_ac26_the_app_token_step_requests_only_contents_write() -> None:
    # A widened token (an extra permission, an owner or repositories input) passes lint, so the whole step is pinned.
    step = _release_step(TOKEN_STEP)
    assert step["id"] == "app"
    assert str(step["uses"]).startswith("actions/create-github-app-token@")
    assert {key: _squash(value) for key, value in step["with"].items()} == RELEASE_APP_TOKEN_INPUTS
    assert set(step) == {"name", "id", "uses", "with"}


def test_ac26_the_checkout_takes_the_tip_of_main_with_full_history_and_the_app_token() -> None:
    step = _release_step(CHECKOUT_STEP)
    assert str(step["uses"]).startswith("actions/checkout@")
    assert step["with"] == {"ref": "main", "fetch-depth": 0, "token": APP_TOKEN}
    assert set(step) == {"name", "uses", "with"}


def test_the_checkout_keeps_the_default_credential_persistence_because_publish_pushes_with_it() -> None:
    # AC-62 exempts this workflow: `git push --atomic` authenticates through the App token the checkout stores in the
    # git config. Setting persist-credentials to false here would make every real release fail at the push.
    step = _release_step(CHECKOUT_STEP)
    assert "persist-credentials" not in step["with"]


def test_the_setup_uv_step_reads_the_pinned_version_and_has_no_other_input() -> None:
    steps = _steps_using(_release_job(), "astral-sh/setup-uv")
    assert [(step.get("name"), step["with"]) for step in steps] == [
        (None, {"version-file": "pyproject.toml", "require-checksums": "true"})
    ]


def test_the_app_token_reaches_only_the_checkout_the_bot_step_and_the_publish_step() -> None:
    holders = [
        step.get("name")
        for step in _steps(_release_job())
        if APP_TOKEN in [*(step.get("with") or {}).values(), *(step.get("env") or {}).values()]
    ]
    assert holders == [CHECKOUT_STEP, BOT_STEP, PUBLISH_STEP]
    assert _read_text(f".github/workflows/{RELEASE_WORKFLOW}").count("steps.app.outputs.token") == 3


@pytest.mark.parametrize(("action", "pin"), list(RELEASE_WORKFLOW_PINS.items()))
def test_the_release_workflow_pins_each_action_to_its_documented_sha_and_release(
    action: str, pin: tuple[str, str]
) -> None:
    lines = [line for line in _uses_lines(RELEASE_WORKFLOW) if line.spec.startswith(f"{action}@")]
    assert [(line.spec, line.comment) for line in lines] == [(f"{action}@{pin[0]}", pin[1])]


def test_the_release_workflow_uses_only_the_three_documented_actions() -> None:
    used = {line.spec.partition("@")[0] for line in _uses_lines(RELEASE_WORKFLOW)}
    assert used == set(RELEASE_WORKFLOW_PINS)


def test_the_bot_identity_step_reads_the_slug_from_the_token_step_and_runs_with_bash() -> None:
    step = _release_step(BOT_STEP)
    assert step["shell"] == "bash"
    assert {key: _squash(value) for key, value in step["env"].items()} == RELEASE_BOT_ENV


def test_the_starting_commit_step_publishes_the_commit_main_was_at_before_psr_ran() -> None:
    step = _release_step(START_STEP)
    assert step["id"] == "start"
    assert step["shell"] == "bash"
    assert _squash(step["run"]) == RELEASE_START_SCRIPT


def test_the_compute_step_runs_the_dry_run_target_or_the_release_target_and_holds_no_token() -> None:
    step = _release_step(COMPUTE_STEP)
    assert step["shell"] == "bash"
    assert _squash(step["run"]) == RELEASE_COMPUTE_SCRIPT
    assert "env" not in step, "PSR must not see the App token (the push is the publish step's)"


def test_ac26_the_publish_step_reaches_the_tool_only_through_env_and_quoted_arguments() -> None:
    step = _release_step(PUBLISH_STEP)
    assert step["shell"] == "bash"
    assert {key: _squash(value) for key, value in step["env"].items()} == RELEASE_PUBLISH_ENV
    assert _squash(step["run"]) == RELEASE_PUBLISH_SCRIPT


def test_no_release_step_script_holds_an_expression() -> None:
    # Section 3.6.3: values reach a script through env: only.
    scripts = _runs(_release_job())
    assert len(scripts) == 4
    assert [script for script in scripts if "${{" in script] == []


def test_the_dispatch_input_reaches_the_job_only_through_its_env() -> None:
    text = _read_text(f".github/workflows/{RELEASE_WORKFLOW}")
    code = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    used = [line.strip() for line in code if re.search(r"\$\{\{[^}]*\binputs\.", line)]
    assert used == [f"DRY_RUN: {RELEASE_DRY_RUN_EXPRESSION}"]


@pytest.mark.parametrize("token", ["--locked", "UV_LOCKED"])
def test_ac56_the_release_workflow_sets_neither_locked_nor_uv_locked(token: str) -> None:
    # PSR's build_command runs `uv lock --upgrade-package`, which a locked mode would refuse.
    assert token not in _read_text(f".github/workflows/{RELEASE_WORKFLOW}")


def test_the_release_workflow_runs_no_uv_command_of_its_own() -> None:
    assert _commands(_all_runs(_workflow(RELEASE_WORKFLOW)), r"(?<![\w-])uvx?\s") == []


@pytest.mark.parametrize(("name", "step"), [("GITHUB_ENV", BOT_STEP), ("GITHUB_OUTPUT", START_STEP)])
def test_each_runner_command_file_is_written_by_exactly_one_documented_step(name: str, step: str) -> None:
    writers = [s.get("name") for s in _steps(_release_job()) if name in str(s.get("run", ""))]
    assert writers == [step]


@pytest.mark.parametrize("name", ["GITHUB_PATH", "GITHUB_STATE"])
def test_the_release_workflow_writes_no_other_runner_command_file(name: str) -> None:
    assert name not in _read_text(f".github/workflows/{RELEASE_WORKFLOW}")


ARGV_STUB = """\
#!/usr/bin/env bash
printf '%s\\0' "$@" > "$STUB_ARGV_FILE"
exit "${STUB_EXIT:-0}"
"""
# A stand-in for gh: it records its arguments, then fails or prints STUB_GH_OUT.
GH_STUB = """\
#!/usr/bin/env bash
printf '%s\\0' "$@" > "$STUB_GH_ARGV"
if [ "${STUB_GH_EXIT:-0}" != 0 ]; then echo "gh: lookup failed" >&2; exit "$STUB_GH_EXIT"; fi
printf '%s\\n' "${STUB_GH_OUT-}"
"""
# A stand-in for git: one line per call, the arguments joined by spaces.
GIT_LOG_STUB = """\
#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$STUB_GIT_LOG"
"""


def _run_release_script(
    tmp_path: Path,
    script: str,
    *,
    env: dict[str, str],
    stubs: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a step script with bash -eo pipefail and the stub programs first on PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name, body in (stubs or {}).items():
        stub = bin_dir / name
        stub.write_text(body, encoding="utf-8")
        stub.chmod(0o755)
    script_path = tmp_path / "step.sh"
    script_path.write_text(script + "\n", encoding="utf-8")
    full_env = {**_clean_env(), "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", **env}
    return _run_command([*BASH_STEP_COMMAND, str(script_path)], cwd=cwd or tmp_path, env=full_env)


def _words(path: Path) -> list[str]:
    return path.read_bytes().decode("utf-8").split("\0")[:-1] if path.exists() else []


def _run_publish_step(tmp_path: Path, *, before: str, dry_run: str) -> list[str]:
    argv_file = tmp_path / "argv"
    env = {"GITHUB_REPOSITORY": "o/r", "BEFORE": before, "DRY_RUN": dry_run, "STUB_ARGV_FILE": str(argv_file)}
    result = _run_release_script(
        tmp_path, str(_release_step(PUBLISH_STEP)["run"]), env=env, stubs={"python3": ARGV_STUB}
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return _words(argv_file)


@pytest.mark.functional
@pytest.mark.parametrize(("dry_run", "flags"), [("", []), ("1", ["--dry-run"])], ids=["release", "dry-run"])
def test_the_publish_step_passes_the_documented_arguments_to_the_tool(
    tmp_path: Path, dry_run: str, flags: list[str]
) -> None:
    before = "a" * 40
    argv = _run_publish_step(tmp_path, before=before, dry_run=dry_run)
    assert argv == ["tools/release_ops.py", "publish", "--repo", "o/r", "--before", before, *flags]


@pytest.mark.functional
@pytest.mark.parametrize("kind", list(INJECTED_VALUES))
def test_the_publish_step_hands_a_hostile_starting_commit_to_the_tool_as_one_argument_and_runs_nothing(
    tmp_path: Path, kind: str
) -> None:
    marker = tmp_path / "pwned"
    before = INJECTED_VALUES[kind].format(marker=marker)
    argv = _run_publish_step(tmp_path, before=before, dry_run="")
    assert argv == ["tools/release_ops.py", "publish", "--repo", "o/r", "--before", before]
    assert not marker.exists(), "the step ran part of an input as a command"


@pytest.mark.functional
@pytest.mark.parametrize(("dry_run", "target"), [("", "release-version"), ("1", "release-dry-run")])
def test_the_compute_step_runs_the_release_target_unless_it_is_a_dry_run(
    tmp_path: Path, dry_run: str, target: str
) -> None:
    argv_file = tmp_path / "argv"
    env = {"DRY_RUN": dry_run, "STUB_ARGV_FILE": str(argv_file)}
    result = _run_release_script(tmp_path, str(_release_step(COMPUTE_STEP)["run"]), env=env, stubs={"make": ARGV_STUB})
    assert result.returncode == 0, result.stdout + result.stderr
    assert _words(argv_file) == [target]


@pytest.mark.functional
@pytest.mark.parametrize("dry_run", ["", "1"], ids=["release", "dry-run"])
def test_the_compute_step_fails_when_make_fails(tmp_path: Path, dry_run: str) -> None:
    # A red PSR run must stop the job before publish: nothing may be pushed after a failed release commit.
    env = {"DRY_RUN": dry_run, "STUB_ARGV_FILE": str(tmp_path / "argv"), "STUB_EXIT": "7"}
    result = _run_release_script(tmp_path, str(_release_step(COMPUTE_STEP)["run"]), env=env, stubs={"make": ARGV_STUB})
    assert result.returncode == 7


PROBE_SLUG = "devbench-release"
PROBE_BOT_ID = "123456"


@dataclass(frozen=True)
class BotRun:
    """What the bot identity step did: its result, the lines it added to GITHUB_ENV and git, and gh's arguments."""

    result: subprocess.CompletedProcess[str]
    github_env: str
    git_calls: list[str]
    gh_argv: list[str]


def _run_bot_step(tmp_path: Path, *, slug: str, bot_id: str = PROBE_BOT_ID, gh_exit: int = 0) -> BotRun:
    tmp_path.mkdir(parents=True, exist_ok=True)
    github_env = tmp_path / "github_env"
    github_env.write_text("", encoding="utf-8")
    git_log = tmp_path / "git_log"
    gh_argv = tmp_path / "gh_argv"
    env = {
        "APP_SLUG": slug,
        "GH_TOKEN": "stub-token-value",
        "GITHUB_ENV": str(github_env),
        "STUB_GH_ARGV": str(gh_argv),
        "STUB_GH_OUT": bot_id,
        "STUB_GH_EXIT": str(gh_exit),
        "STUB_GIT_LOG": str(git_log),
    }
    result = _run_release_script(
        tmp_path, str(_release_step(BOT_STEP)["run"]), env=env, stubs={"gh": GH_STUB, "git": GIT_LOG_STUB}
    )
    calls = git_log.read_text(encoding="utf-8").splitlines() if git_log.exists() else []
    return BotRun(result, github_env.read_text(encoding="utf-8"), calls, _words(gh_argv))


@pytest.mark.functional
def test_the_bot_identity_step_sets_the_git_identity_and_exports_the_commit_author(tmp_path: Path) -> None:
    run = _run_bot_step(tmp_path, slug=PROBE_SLUG)
    bot = f"{PROBE_SLUG}[bot]"
    email = f"{PROBE_BOT_ID}+{bot}@users.noreply.github.com"
    assert run.result.returncode == 0, run.result.stdout + run.result.stderr
    assert run.gh_argv == ["api", f"users/{bot}", "--jq", ".id"]
    assert run.git_calls == [f"config user.name {bot}", f"config user.email {email}"]
    assert run.github_env == f"GIT_COMMIT_AUTHOR={bot} <{email}>\n"


# A value of either kind that could add a line to GITHUB_ENV, or be read as something other than a login or an id.
HOSTILE_SLUGS = ["", "A", "-x", "x-", "a b", "a\nGIT_COMMIT_AUTHOR=evil", "a[bot]", "a;b", "$(touch {marker})"]
HOSTILE_BOT_IDS = ["", "abc", "12abc", "12 34", "1\nGIT_COMMIT_AUTHOR=evil", "-1", "1.5"]


@pytest.mark.functional
@pytest.mark.parametrize("slug", HOSTILE_SLUGS)
def test_the_bot_identity_step_refuses_a_slug_that_is_not_a_login_before_it_calls_anything(
    tmp_path: Path, slug: str
) -> None:
    marker = tmp_path / "pwned"
    run = _run_bot_step(tmp_path, slug=slug.format(marker=marker))
    assert run.result.returncode != 0
    assert (run.github_env, run.git_calls, run.gh_argv) == ("", [], [])
    assert not marker.exists()


@pytest.mark.functional
@pytest.mark.parametrize("bot_id", HOSTILE_BOT_IDS)
def test_the_bot_identity_step_refuses_an_id_that_is_not_a_number_and_writes_nothing(
    tmp_path: Path, bot_id: str
) -> None:
    run = _run_bot_step(tmp_path, slug=PROBE_SLUG, bot_id=bot_id)
    assert run.result.returncode != 0
    assert (run.github_env, run.git_calls) == ("", [])


@pytest.mark.functional
def test_the_bot_identity_step_fails_when_the_lookup_fails_and_writes_nothing(tmp_path: Path) -> None:
    run = _run_bot_step(tmp_path, slug=PROBE_SLUG, gh_exit=1)
    assert run.result.returncode != 0
    assert (run.github_env, run.git_calls) == ("", [])


@pytest.mark.functional
def test_the_bot_identity_step_never_prints_the_token(tmp_path: Path) -> None:
    for run in (_run_bot_step(tmp_path / "ok", slug=PROBE_SLUG), _run_bot_step(tmp_path / "bad", slug="A")):
        assert "stub-token-value" not in run.result.stdout + run.result.stderr


@pytest.mark.functional
def test_the_starting_commit_step_writes_the_head_commit_as_its_output(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _, head = _init_probe_repo(repo)
    output = tmp_path / "output"
    output.write_text("", encoding="utf-8")
    result = _run_release_script(
        tmp_path, str(_release_step(START_STEP)["run"]), env={"GITHUB_OUTPUT": str(output)}, cwd=repo
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert output.read_text(encoding="utf-8") == f"sha={head}\n"


# ===========================================================================
# PR C, AC-25 and AC-37: [tool.semantic_release] in pyproject.toml (Section 5.1)
# ===========================================================================

# Section 5.1: the whole block, as tomllib reads it, except `version_variables`, which AC-44 compares (PR D, D28). The
# `commit_parser_options` table is PR A's and is compared by its own test above.
SEMANTIC_RELEASE_BLOCK = {
    "tag_format": "{version}",
    "version_toml": ["pyproject.toml:project.version"],
    "allow_zero_version": True,
    "major_on_zero": True,
    "commit_parser": "conventional",
    "commit_message": "chore(release): {version}",
    "build_command": 'uv lock --upgrade-package "$PACKAGE_NAME"\ngit add uv.lock\n',
    "branches": {"main": {"match": "main", "prerelease": False}},
    "commit_parser_options": COMMIT_PARSER_OPTIONS,
    "changelog": {
        "mode": "update",
        "insertion_flag": "<!-- version list -->",
        "template_dir": ".github/psr-templates",
        "exclude_commit_patterns": [r"chore\(release\): .*"],
        "default_templates": {"changelog_file": "CHANGELOG.md", "output_format": "md"},
    },
    "remote": {"type": "github"},
    "publish": {"upload_to_vcs_release": False},
}
PSR_PACKAGE = "python-semantic-release"
SEMVER_VALUE = re.compile(r"\d+\.\d+\.\d+")


def _semantic_release() -> dict[str, Any]:
    block = _pyproject().get("tool", {}).get("semantic_release")
    assert isinstance(block, dict), "pyproject.toml has no [tool.semantic_release] table"
    return block


def _version_toml_value(path: Path, dotted_key: str) -> Any:
    """The value at ``dotted_key`` (``project.version``) of the TOML file ``path``, or None when it is absent."""
    node: Any = tomllib.loads(path.read_text(encoding="utf-8"))
    for key in dotted_key.split("."):
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node


def _version_variable_matches(path: Path, name: str) -> list[tuple[int, str]]:
    """``(line, semver)`` of each place ``name`` holds a semver in ``path``, in file order.

    A place is a JSON or YAML ``name: x``, or a ``name = "x"`` line, as in a marketplace file whose ``metadata``
    and plugin entry both carry a ``version``.
    """
    text = path.read_text(encoding="utf-8")
    pattern = rf"""(?<![\w-])["']?{re.escape(name)}["']?\s*[:=]\s*["']?(?P<value>{SEMVER_VALUE.pattern})["',}}\]\s]*$"""
    return [
        (text.count("\n", 0, match.start("value")) + 1, match["value"])
        for match in re.finditer(pattern, text, re.MULTILINE)
    ]


def _version_variable_entries() -> list[tuple[str, str]]:
    """``(path, name)`` of each ``version_variables`` entry (``path:name[:format]``)."""
    entries = _semantic_release().get("version_variables")
    assert entries, "[tool.semantic_release] has no version_variables (PR D, D28)"
    return [(entry.split(":")[0], entry.split(":")[1]) for entry in entries]


@dataclass(frozen=True)
class VersionField:
    """One place a release writes the version: the file, where in it, and what it holds now (None when absent)."""

    path: str
    field: str
    value: Any


def _version_toml_fields() -> list[VersionField]:
    fields: list[VersionField] = []
    for entry in _semantic_release()["version_toml"]:
        path, _, key = entry.partition(":")
        assert (REPO_ROOT / path).is_file(), f"version_toml names {path}, which does not exist"
        fields.append(VersionField(path, key, _version_toml_value(REPO_ROOT / path, key)))
    return fields


def _version_variable_fields() -> list[VersionField]:
    fields: list[VersionField] = []
    for path, name in _version_variable_entries():
        assert (REPO_ROOT / path).is_file(), f"version_variables names {path}, which does not exist"
        matches = _version_variable_matches(REPO_ROOT / path, name)
        fields.extend(VersionField(path, f"`{name}` at line {line}", value) for line, value in matches)
        if not matches:
            fields.append(VersionField(path, f"`{name}`", None))
    return fields


def _lock_version_field() -> VersionField:
    """The version ``uv.lock`` records for the project's own package."""
    name = _pyproject()["project"]["name"]
    packages = tomllib.loads(_read_text("uv.lock"))["package"]
    versions = [package["version"] for package in packages if package["name"] == name]
    assert len(versions) == 1, f"uv.lock must hold exactly one package named {name}, found {len(versions)}"
    return VersionField("uv.lock", f"package {name}", versions[0])


def _tracked_version_fields() -> list[VersionField]:
    """Every field a release writes the version into: ``version_toml``, ``version_variables`` and the lock."""
    return [*_version_toml_fields(), *_version_variable_fields(), _lock_version_field()]


def test_ac25_pyproject_holds_the_section_5_1_block_except_version_variables() -> None:
    block = {key: value for key, value in _semantic_release().items() if key != "version_variables"}
    assert block == SEMANTIC_RELEASE_BLOCK


def test_ac25_the_comment_above_the_block_says_psr_runs_through_a_pinned_uvx_and_is_no_dependency() -> None:
    lines = _read_text("pyproject.toml").splitlines()
    header = lines.index("[tool.semantic_release]")
    comment: list[str] = []
    for line in reversed(lines[:header]):
        if not line.startswith("#"):
            break
        comment.insert(0, line.removeprefix("#").strip())
    text = " ".join(comment)
    assert "uvx" in text
    assert "Makefile" in text
    assert "not a project dependency" in text.lower()
    assert "docs/releasing.md" in text


def test_ac25_the_template_directory_does_not_exist_so_psr_uses_its_built_in_templates() -> None:
    template_dir = _semantic_release()["changelog"]["template_dir"]
    assert not (REPO_ROOT / template_dir).exists(), f"{template_dir} exists: PSR would use it instead of its default"


def test_ac25_every_version_toml_path_exists_and_holds_a_semver() -> None:
    fields = _version_toml_fields()
    assert fields, "version_toml names no file"
    for field in fields:
        assert isinstance(field.value, str) and SEMVER_VALUE.fullmatch(field.value), (
            f"{field.path} {field.field} holds {field.value!r}, not a semver"
        )


def test_ac25_every_version_variables_path_exists_and_holds_a_semver() -> None:
    for field in _version_variable_fields():
        assert field.value is not None, f"{field.path} holds no semver for {field.field}"


@pytest.mark.parametrize(
    ("filename", "text", "name", "expected"),
    [
        ("plugin.json", '{\n  "name": "x",\n  "version": "1.2.3"\n}\n', "version", [(3, "1.2.3")]),
        ("plugin.json", '{"version": "1.2.3-rc1"}\n', "version", []),
        ("plugin.json", '{"version": "latest"}\n', "version", []),
        ("plugin.json", '{"name": "x"}\n', "version", []),
        (
            "marketplace.json",
            '{\n  "metadata": {\n    "version": "1.2.3"\n  },\n  "version": "4.5.6"\n}\n',
            "version",
            [(3, "1.2.3"), (5, "4.5.6")],
        ),
        ("module.py", '__version__ = "4.5.6"\n', "__version__", [(1, "4.5.6")]),
        ("module.py", "__version__ = '4.5.6'\n", "__version__", [(1, "4.5.6")]),
        ("config.toml", 'version = "7.8.9"\n', "version", [(1, "7.8.9")]),
        ("config.yml", "version: 7.8.9\n", "version", [(1, "7.8.9")]),
        ("config.yml", "other_version: 7.8.9\n", "version", []),
    ],
)
def test_the_version_variable_reader_finds_every_semver_in_each_file_kind_and_nothing_else(
    tmp_path: Path, filename: str, text: str, name: str, expected: list[tuple[int, str]]
) -> None:
    path = tmp_path / filename
    path.write_text(text, encoding="utf-8")
    assert _version_variable_matches(path, name) == expected


@pytest.mark.parametrize("text", ['{"version": "1.2.3"}\n', 'version = "1.2.3"\n'])
def test_a_version_variable_that_holds_no_semver_is_found_by_its_absence(tmp_path: Path, text: str) -> None:
    path = tmp_path / "file"
    path.write_text(text, encoding="utf-8")
    assert _version_variable_matches(path, "other") == []


def test_the_version_toml_reader_finds_dotted_keys_and_reports_a_missing_one_as_none(tmp_path: Path) -> None:
    path = tmp_path / "pyproject.toml"
    path.write_text('[project]\nversion = "1.2.3"\n', encoding="utf-8")
    assert _version_toml_value(path, "project.version") == "1.2.3"
    assert _version_toml_value(path, "project.missing") is None
    assert _version_toml_value(path, "project.version.deeper") is None
    assert _version_toml_value(path, "tool.version") is None


def test_the_release_tool_reads_the_tracked_files_the_contract_tests_check() -> None:
    config = release_ops.load_release_config(REPO_ROOT / "pyproject.toml")
    version_files = {entry.partition(":")[0] for entry in _semantic_release()["version_toml"]}
    version_files |= {path for path, _ in _version_variable_entries()}
    assert config.tracked == version_files | {"CHANGELOG.md", "uv.lock"}
    assert config.package == _pyproject()["project"]["name"]


def _declared_requirements() -> list[str]:
    project = _pyproject()
    groups = [*project["project"].get("dependencies", [])]
    for requirements in project["project"].get("optional-dependencies", {}).values():
        groups.extend(requirements)
    for requirements in project.get("dependency-groups", {}).values():
        groups.extend(requirement for requirement in requirements if isinstance(requirement, str))
    return groups


def test_ac37_no_dependency_table_names_python_semantic_release() -> None:
    requirements = _declared_requirements()
    assert requirements, "no dependency was read, so the check proves nothing"
    assert [r for r in requirements if PSR_PACKAGE in r.lower().replace("_", "-")] == []


def test_ac37_uv_lock_names_no_python_semantic_release_package() -> None:
    lock = tomllib.loads(_read_text("uv.lock"))
    names = {package["name"] for package in lock["package"]}
    assert "devbench" in names
    assert PSR_PACKAGE not in names
    assert PSR_PACKAGE not in _read_text("uv.lock")


# ===========================================================================
# PR C, AC-35: CHANGELOG.md keeps its history byte for byte below the version-list marker (Section 5.3)
# ===========================================================================

CHANGELOG = "CHANGELOG.md"
CHANGELOG_MARKER = "<!-- version list -->"
CHANGELOG_HISTORY_HEADING = "## [0.6.0] -- 2026-08-20"
# SHA-256 of the file's bytes from the history heading to the end (188,027 bytes at the commit before PR C).
CHANGELOG_HISTORY_SHA256 = "d60261edb1a6f40af373f1bd6ce76ebb13de01cf122f241096c320cf59294428"
# Section 5.3: the intro the release workflow's output sits below.
CHANGELOG_INTRO = (
    "# Changelog\n"
    "\n"
    "All notable changes to devbench are documented in this file. Entries above\n"
    "the version-list marker are generated from conventional commit messages by\n"
    "the release workflow (see docs/releasing.md); do not edit them by hand.\n"
    "Entries from 0.6.0 down were written by hand in the\n"
    "[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) format and are kept\n"
    "as they are.\n"
)
# PSR's built-in Markdown template writes `## v<version> (<date>)` (the `v` is fixed in the template, so it is there
# although the tag has none).
GENERATED_CHANGELOG_HEADING = re.compile(r"## v\d+\.\d+\.\d+ \(\d{4}-\d{2}-\d{2}\)")


def _line_start(data: bytes, line: str) -> int:
    """The offset of the one line of ``data`` that is exactly ``line``."""
    starts = [match.start() for match in re.finditer(rb"^" + re.escape(line.encode("utf-8")) + rb"$", data, re.M)]
    assert len(starts) == 1, f"CHANGELOG.md needs exactly one line `{line}`, found {len(starts)}"
    return starts[0]


def _changelog_history_digest(data: bytes) -> str:
    return hashlib.sha256(data[_line_start(data, CHANGELOG_HISTORY_HEADING) :]).hexdigest()


def test_ac35_the_changelog_history_is_byte_for_byte_what_it_was_before_the_pipeline() -> None:
    assert _changelog_history_digest((REPO_ROOT / CHANGELOG).read_bytes()) == CHANGELOG_HISTORY_SHA256


def test_ac35_a_generated_section_above_the_history_does_not_change_its_digest_and_an_edit_inside_it_does() -> None:
    data = (REPO_ROOT / CHANGELOG).read_bytes()
    marker = _line_start(data, CHANGELOG_MARKER)
    added = data[:marker] + b"<!-- version list -->\n\n## v9.9.9 (2030-01-01)\n\n- a change\n" + data[marker + 21 :]
    assert _changelog_history_digest(added) == _changelog_history_digest(data)
    history = _line_start(data, CHANGELOG_HISTORY_HEADING)
    assert _changelog_history_digest(data[: history + 40] + b"X" + data[history + 41 :]) != CHANGELOG_HISTORY_SHA256
    assert _changelog_history_digest(data + b"\n") != CHANGELOG_HISTORY_SHA256


def test_the_changelog_starts_with_the_section_5_3_intro_and_the_marker() -> None:
    text = _read_text(CHANGELOG)
    assert text.startswith(f"{CHANGELOG_INTRO}\n{CHANGELOG_MARKER}\n\n")


def test_ac35_the_marker_sits_once_above_the_history_and_only_generated_sections_sit_between() -> None:
    data = (REPO_ROOT / CHANGELOG).read_bytes()
    marker = _line_start(data, CHANGELOG_MARKER)
    history = _line_start(data, CHANGELOG_HISTORY_HEADING)
    assert marker < history
    generated = data[marker:history].decode("utf-8")
    headings = [line for line in generated.splitlines() if line.startswith("## ")]
    assert [line for line in headings if not GENERATED_CHANGELOG_HEADING.fullmatch(line)] == []
    assert generated.endswith("\n\n"), "a blank line separates the generated sections from the history"


@pytest.mark.parametrize(
    ("heading", "valid"),
    [
        ("## v0.6.1 (2026-12-21)", True),
        ("## v10.20.30 (2030-01-01)", True),
        ("## 0.6.1 (2026-12-21)", False),
        ("## [0.6.1] -- 2026-12-21", False),
        ("## v0.6.1", False),
        ("### v0.6.1 (2026-12-21)", False),
    ],
)
def test_the_generated_heading_pattern_accepts_only_psrs_version_heading(heading: str, valid: bool) -> None:
    assert bool(GENERATED_CHANGELOG_HEADING.fullmatch(heading)) is valid


# ===========================================================================
# PR C, AC-64 and Section 4.4: the release Makefile targets and the PSR pin
# ===========================================================================

PSR_VARIABLE = (
    "uvx --exclude-newer $(UVX_EXCLUDE_NEWER) --from python-semantic-release==$(PSR_VERSION) semantic-release"
)


def test_makefile_holds_the_psr_pin_once_as_an_exact_version_and_runs_it_through_pinned_uvx() -> None:
    text = _makefile_text()
    variables = _make_variables(text)
    assert re.fullmatch(r"\d+\.\d+\.\d+", variables.get("PSR_VERSION", "")), variables.get("PSR_VERSION")
    assert variables.get("PSR") == PSR_VARIABLE
    assert text.count("python-semantic-release==") == 1, "the PSR package is pinned once, in the PSR variable"
    assert text.count("PSR_VERSION") == 2, "PSR_VERSION is defined once and used once"


def test_makefile_defines_the_psr_variable_after_every_variable_it_expands() -> None:
    # `:=` expands when it is read, so PSR before its parts would run `uvx --exclude-newer  --from ...==`.
    lines = _makefile_text().splitlines()
    defined = {
        name: next(i for i, line in enumerate(lines) if line.startswith(f"{name} :="))
        for name in ("PSR_VERSION", "UVX_EXCLUDE_NEWER", "PSR")
    }
    assert defined["PSR"] > defined["PSR_VERSION"]
    assert defined["PSR"] > defined["UVX_EXCLUDE_NEWER"]


@pytest.mark.parametrize(
    ("target", "flags"),
    [
        ("release-dry-run", "-v --noop version --no-push --no-vcs-release"),
        ("release-version", "-v version --no-push --no-vcs-release"),
    ],
)
def test_the_release_targets_never_push_and_never_create_a_release_and_only_the_dry_run_is_noop(
    target: str, flags: str
) -> None:
    (line,) = [_strip_recipe_prefix(line) for line in _recipe(_makefile_text(), target)]
    assert _squash(line) == f"$(PSR) {flags}"
    assert ("--noop" in line) is (target == "release-dry-run")


@pytest.mark.functional
@pytest.mark.parametrize(
    ("target", "flags"),
    [
        ("release-dry-run", "-v --noop version --no-push --no-vcs-release"),
        ("release-version", "-v version --no-push --no-vcs-release"),
    ],
)
def test_make_expands_each_release_target_to_the_pinned_psr_call_without_running_it(target: str, flags: str) -> None:
    variables = _make_variables(_makefile_text())
    result = _make("-n", target)
    assert result.returncode == 0, result.stderr
    expected = (
        f"uvx --exclude-newer {variables['UVX_EXCLUDE_NEWER']} "
        f"--from python-semantic-release=={variables['PSR_VERSION']} semantic-release {flags}"
    )
    assert [_squash(line) for line in result.stdout.splitlines()] == [expected]


# ===========================================================================
# PR C, Section 8: docs/releasing.md carries the release flow, the tracked files, the states and the messages
# ===========================================================================

RELEASE_SECTION = "The release"
RELEASE_MESSAGES_HEADING = "Release messages"
PUBLISH_MESSAGE_IDS = (
    *(f"E-PUB-{number:02d}" for number in range(1, 11)),
    "W-PUB-01",
    *(f"I-PUB-{number:02d}" for number in range(1, 6)),
)
PUBLISH_MESSAGE_ROW = re.compile(r"^\|\s*(?P<id>[EWI]-PUB-\d+)\s*\|")
# Section 7.5: the first cell of each row of the release state table.
RELEASE_STATES = ("S0", "S1", "S2", "S3", "S4", "S5", "S6", "S7", "Concurrency")
STATE_ROW = re.compile(r"^\|\s*(?P<state>S\d|Concurrency)\b")
# Sentences PR C makes false: the release automation runs now.
STALE_RELEASE_PHRASES = (
    "No release automation runs yet",
    "Nothing releases from `main` yet",
    "the planned release automation",
    "release automation, which is still planned",
    "the planned reader",
    "once the release automation exists",
)


def test_releasing_doc_no_longer_calls_the_release_automation_planned_or_missing() -> None:
    text = _read_text(RELEASING_DOC)
    stale = [phrase for phrase in STALE_RELEASE_PHRASES if phrase in text]
    assert not stale, f"{RELEASING_DOC} still says {stale}"


def test_releasing_doc_says_what_a_release_run_does_and_how_to_run_it_without_changing_anything() -> None:
    section = _doc_section(RELEASING_DOC, RELEASE_SECTION)
    for expected in (
        "release.yml",
        "main-writer",
        "chore(release): X.Y.Z",
        "git push --atomic",
        "make release-dry-run",
        "gh workflow run release.yml",
        "-f dry_run=false",
        "`dry_run` input defaults to `true`",
        "No release will be made",
        "No release: no releasable commits since",
        "<!-- version list -->",
        "only releases from a branch named `main`",
    ):
        assert expected in section, f"`{RELEASE_SECTION}` lacks `{expected}`"


def _first_position(pattern: str, text: str) -> int:
    match = re.search(pattern, text)
    assert match, f"the paragraph lacks `{pattern}`"
    return match.start()


def test_releasing_doc_states_psrs_step_order_the_non_failures_and_the_operator_cautions() -> None:
    section = _doc_section(RELEASING_DOC, RELEASE_SECTION)
    (paragraph,) = [text for text in section.split("\n\n") if "then the `version_variables` files" in text]
    order = [r"\bchangelog\b", "`version_toml`", "`version_variables`", "`build_command`", r"\bcommit\b", r"\btag\b"]
    positions = [_first_position(pattern, paragraph) for pattern in order]
    assert positions == sorted(positions), "the paragraph must list PSR's steps in the order it runs them"
    for expected in (
        "WARNING",  # S7: two warning lines appear on every run and are not a failure
        "main-merge-gate",  # R2: the App must be a bypass actor or the push is refused (E-PUB-06)
        "bypass",
        "persist-credentials",
        "--cleanup-tag",  # E2E-8: the tag ruleset forbids deleting a tag
        "build: refresh uv.lock",  # S1: the first release rewrites the lock's revision line
        "observed in operation",  # S12: the 422 already_exists shape is not documented by GitHub
    ):
        assert expected in section, f"`{RELEASE_SECTION}` lacks `{expected}`"


def test_releasing_doc_lists_the_tracked_files_the_release_tool_reads_and_forbids_editing_them_by_hand() -> None:
    section = _doc_section(RELEASING_DOC, RELEASE_SECTION, "Tracked files")
    tracked = release_ops.load_release_config(REPO_ROOT / "pyproject.toml").tracked
    missing = [path for path in sorted(tracked) if f"`{path}`" not in section]
    assert not missing, f"`Tracked files` does not list {missing}"
    assert "Do not edit `CHANGELOG.md` or any version field by hand" in section
    assert "E-PUB-04" in section


def test_releasing_doc_shows_the_changelog_section_psr_wrote_in_a_probe_run() -> None:
    section = _doc_section(RELEASING_DOC, RELEASE_SECTION, "What the changelog looks like")
    blocks = re.findall(r"^```[a-z]*\n(.*?)^```", section, re.MULTILINE | re.DOTALL)
    assert blocks, "no fenced block shows the rendering"
    rendering = blocks[0].splitlines()
    assert GENERATED_CHANGELOG_HEADING.fullmatch(rendering[0]), f"first line of the rendering is {rendering[0]!r}"
    assert any(line.startswith("### ") for line in rendering), "the rendering shows no group heading"
    assert "```" not in "\n".join(rendering)


def test_releasing_doc_shows_the_wording_of_the_psr_log() -> None:
    section = _doc_section(RELEASING_DOC, RELEASE_SECTION, "What the PSR log says")
    blocks = re.findall(r"^```[a-z]*\n(.*?)^```", section, re.MULTILINE | re.DOTALL)
    assert len(blocks) >= 2, "the section shows the log of a release and the log of a run with nothing to release"
    assert any("No release will be made" in block for block in blocks)
    assert any(re.search(r"\b\d+\.\d+\.\d+\b", block) and "No release will be made" not in block for block in blocks)


def test_releasing_doc_lists_each_state_of_the_release_job_once_with_its_recovery() -> None:
    section = _doc_section(RELEASING_DOC, RELEASE_SECTION, "States and recovery")
    rows = _table_rows(section, STATE_ROW)
    assert list(rows) == list(RELEASE_STATES)
    assert [state for state, lines in rows.items() if len(lines) != 1] == []
    assert all(row[0].count("|") >= 6 for row in rows.values()), "each row has the five columns of Section 7.5"


def test_releasing_doc_troubleshooting_covers_every_publish_message_once_with_the_text_the_tool_prints() -> None:
    section = _doc_section(RELEASING_DOC, "Troubleshooting by message id", RELEASE_MESSAGES_HEADING)
    rows = _table_rows(section, PUBLISH_MESSAGE_ROW)
    assert list(rows) == list(PUBLISH_MESSAGE_IDS)
    assert [message for message, lines in rows.items() if len(lines) != 1] == []
    catalog: dict[str, list[release_ops.Entry]] = {}
    for entry in vars(release_ops).values():
        if isinstance(entry, release_ops.Entry) and entry.gate_id in PUBLISH_MESSAGE_IDS:
            catalog.setdefault(str(entry.gate_id), []).append(entry)
    assert set(catalog) == set(PUBLISH_MESSAGE_IDS)
    for message_id in PUBLISH_MESSAGE_IDS:
        (row,) = rows[message_id]
        fragments = [
            fragment.strip()
            for entry in catalog[message_id]
            for fragment in re.split(r"\{[a-z0-9_]+\}", entry.template)
            if len(fragment.strip()) >= TEMPLATE_FRAGMENT_MIN_LENGTH
        ]
        assert fragments, f"{message_id}: no phrase of its template to look for"
        for fragment in fragments:
            assert fragment in row, f"{message_id}: the doc row lacks `{fragment}`"


def test_releasing_doc_troubleshooting_states_the_exit_codes_of_publish_and_the_one_uncatalogued_error() -> None:
    section = _doc_section(RELEASING_DOC, "Troubleshooting by message id", RELEASE_MESSAGES_HEADING)
    intro = section.split("| ID |", 1)[0]
    for expected in ("tools/release_ops.py publish", "1 refused", "3 configuration", "4 the push or GitHub"):
        assert expected in intro, f"the intro lacks `{expected}`"
    assert "git <command> failed: <reason>" in section


def test_releasing_doc_publish_rows_say_that_a_guard_refusal_leaves_the_remote_unchanged() -> None:
    section = _doc_section(RELEASING_DOC, "Troubleshooting by message id", RELEASE_MESSAGES_HEADING)
    rows = _table_rows(section, PUBLISH_MESSAGE_ROW)
    for message_id in ("E-PUB-01", "E-PUB-02", "E-PUB-03", "E-PUB-04", "E-PUB-05", "E-PUB-10"):
        assert "nothing was pushed" in rows[message_id][0].lower(), message_id
    assert "neither ref changed" in rows["E-PUB-06"][0]


def test_releasing_doc_names_the_psr_pin_variable_not_its_value() -> None:
    section = _doc_section(RELEASING_DOC, TOOLCHAIN_PINS_HEADING, "python-semantic-release")
    assert "`PSR_VERSION`" in section
    assert "never a project dependency" in section
    assert _make_variables(_makefile_text())["PSR_VERSION"] not in _read_text(RELEASING_DOC)


# ---------------------------------------------------------------------------
# PR C fix round: what the reviews found false or missing in docs/releasing.md
# ---------------------------------------------------------------------------

# Sentences the reviews showed to be false; each is wrong for the reason in the comment next to it.
FALSE_RELEASE_CLAIMS = (
    "Three commands run the same steps and change nothing",  # the third one (dry_run=false) is a real run
    "cannot write to GitHub",  # the checkout persists the App token, which everything the PSR step runs can read
    "re-run, or any later merge",  # a later merge that releases never creates an older missing release
    "is harmless, because the next run releases",  # a newer run, a dry run included, replaces a pending run
    "A GitHub call failed after the push",  # the lookup also fails in a re-run or a dry run, before any push
)


@pytest.mark.parametrize("claim", FALSE_RELEASE_CLAIMS)
def test_releasing_doc_makes_none_of_the_claims_the_reviews_found_false(claim: str) -> None:
    assert claim not in _read_text(RELEASING_DOC)


def test_releasing_doc_says_the_credential_the_checkout_persists_is_readable_by_the_psr_step() -> None:
    section = _doc_section(RELEASING_DOC, RELEASE_SECTION, "What the PSR log says")
    (paragraph,) = [text for text in section.split("\n\n") if text.startswith("PSR prints two `WARNING` lines")]
    assert "persisted credential" in paragraph
    assert "no token in the environment of the PSR step" in paragraph
    # The controls the page names are the ones that exist: the exact pin, the date cut-off and the guards.
    for control in ("pin", "`--exclude-newer`", "E-PUB-01 to E-PUB-05"):
        assert control in paragraph, f"the paragraph does not name the control `{control}`"


def test_releasing_doc_dry_runs_name_two_commands_that_change_nothing_and_one_real_run() -> None:
    section = _doc_section(RELEASING_DOC, RELEASE_SECTION, "Dry runs")
    assert section.count("change nothing") >= 1
    intro = section.split("\n- ", 1)[0]
    assert "Two commands" in intro
    assert "third" in intro and "real run" in intro


def test_releasing_doc_s3_recovery_is_a_dispatch_because_a_later_releasing_merge_never_creates_the_old_release() -> (
    None
):
    rows = _table_rows(_doc_section(RELEASING_DOC, RELEASE_SECTION, "States and recovery"), STATE_ROW)
    (row,) = rows["S3"]
    assert "gh workflow run release.yml -f dry_run=false" in row
    assert "newest tag" in row
    assert "later merge that releases" in row


def test_releasing_doc_concurrency_row_says_any_newer_run_replaces_a_pending_one_and_how_to_recover() -> None:
    rows = _table_rows(_doc_section(RELEASING_DOC, RELEASE_SECTION, "States and recovery"), STATE_ROW)
    (row,) = rows["Concurrency"]
    assert "dry-run dispatch" in row
    assert "replaces" in row
    assert "the next push" in row
    assert "-f dry_run=false" in row


def test_releasing_doc_release_messages_warn_that_a_summary_failure_after_a_push_exits_3_with_the_release_done() -> (
    None
):
    section = _doc_section(RELEASING_DOC, "Troubleshooting by message id", RELEASE_MESSAGES_HEADING)
    intro = section.split("| ID |", 1)[0]
    assert "job summary that cannot be written" in intro
    assert "exits 3" in intro
    assert "the release is done" in intro
    assert "do not run it again expecting another result" in intro


def test_releasing_doc_e_pub_07_row_names_the_lookup_of_a_rerun_and_of_a_dry_run() -> None:
    section = _doc_section(RELEASING_DOC, "Troubleshooting by message id", RELEASE_MESSAGES_HEADING)
    (row,) = _table_rows(section, PUBLISH_MESSAGE_ROW)["E-PUB-07"]
    assert "release lookup" in row
    assert "re-run or a dry run" in row
    assert "nothing was pushed" in row.lower()


def test_releasing_doc_says_what_the_release_guards_refuse_beyond_a_file_list_and_what_is_masked() -> None:
    messages = _doc_section(RELEASING_DOC, "Troubleshooting by message id", RELEASE_MESSAGES_HEADING)
    assert "the base64 form git sends it in" in messages.split("| ID |", 1)[0]
    (row,) = _table_rows(messages, PUBLISH_MESSAGE_ROW)["E-PUB-04"]
    for phrase in ("`<path> (mode <old> to <new>)`", "`160000` submodule", "`.gitmodules` says to ignore it"):
        assert phrase in row, f"the E-PUB-04 row lacks {phrase}"
    tracked = _doc_section(RELEASING_DOC, RELEASE_SECTION, "Tracked files")
    assert "other than an edit of its content" in tracked
    assert "`-diff` or `binary` attribute" in tracked


def test_releasing_doc_grammar_refuses_skip_directives_and_em_dashes_in_one_bullet() -> None:
    grammar = _doc_section(RELEASING_DOC, "The PR title rule", "Grammar")
    (rule,) = [line for line in grammar.splitlines() if "skip directive" in line]
    assert rule.startswith("- ")
    assert all(f"`{directive}`" in rule for directive in ct.SKIP_DIRECTIVES)
    assert "any letter case" in rule
    assert "em dash" in rule
    assert "`release` workflow" in rule
    assert "`CHANGELOG.md`" in rule


def test_releasing_doc_recovers_a_merge_that_started_no_release_run_with_a_real_dispatch() -> None:
    section = _doc_section(RELEASING_DOC, RELEASE_SECTION, "Cautions")
    (caution,) = [line for line in section.splitlines() if "skip directive" in line]
    assert caution.startswith("- ")
    assert "break-glass" in caution
    assert "gh workflow run release.yml -f dry_run=false" in caution


# ===========================================================================
# PR D, AC-44 and AC-69: the plugin manifests track the release version, and the README names this repository
# ===========================================================================

# The pattern PSR 10.7.0 builds for a `version_variables` entry named `version`
# (semantic_release/version/declarations/pattern.py): an optionally quoted name that is not part of a longer word,
# one of `:`, `=`, `==`, `:=`, `@` or a space, then an optionally quoted semver. PSR rewrites every match in a file
# wherever it sits, so a description that reads `version 1.2.3` would be rewritten by a release too (S9).
_PSR_PRERELEASE_PART = r"(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)"
_PSR_SEMVER = (
    r"(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    rf"(?:-(?P<prerelease>{_PSR_PRERELEASE_PART}(?:\.{_PSR_PRERELEASE_PART})*))?"
    r"(?:\+(?P<buildmetadata>[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?"
)
PSR_VERSION_PATTERN = re.compile(
    r"""(?P<quote1>['"])?(?<![\w.-])version(?P=quote1)?"""
    r"""(?:\s{0,8}:\s{0,8}[^\s=:][^=:=]{0,100})?"""
    r"""\s{0,8}(:=|==|[:=@ ])\s{0,8}"""
    rf"""(?P<quote2>['"])?(?P<version>{_PSR_SEMVER})(?P=quote2)?""",
    re.MULTILINE | re.VERBOSE,
)

README_ISSUES_LINK = "https://github.com/matthew-dresden/devbench/issues"
README_ISSUES_LINK_TEXT = "open GitHub issues"
OLD_ISSUES_PATH = "cay" + "lent-solutions/devbench/issues"
# Section 0.7, 1.5 and D28: the facts the Tracked files section of docs/releasing.md states about the plugin manifests.
LOCKSTEP_DOC_TERMS = (
    "lockstep",
    "`version_variables`",
    "Claude Code keeps",
    "pinned to the `version`",
    "typed `fix` or `feat`",
    "marketplace `owner` is not release metadata",
)
STALE_PLUGIN_RELEASE_PHRASES = (
    "`version_variables` is not set yet",
    "`PR D` the planned pull request",
)
# What the page said about the release commit before PR D: three files, and only pyproject.toml given a version.
STALE_RELEASE_COMMIT_PHRASES = (
    "touching `pyproject.toml`, `uv.lock` and `CHANGELOG.md`",
    "only `pyproject.toml`",
    "three files",
    "3 files",
)
PSR_LOG_SECTION = "What the PSR log says"
NOP_VERSION_PATHS_LINE = "[NOP] would have updated versions in the following paths:"


def _psr_version_matches(text: str) -> list[str]:
    """The values PSR's `version_variables` pattern for the name `version` finds in ``text``."""
    return [match["version"] for match in PSR_VERSION_PATTERN.finditer(text)]


def test_ac44_version_variables_lists_exactly_the_four_plugin_manifests_of_section_5_1() -> None:
    listed = _semantic_release().get("version_variables")
    assert listed == PLUGIN_VERSION_VARIABLES, (
        f"[tool.semantic_release] version_variables is {listed!r}, expected {PLUGIN_VERSION_VARIABLES!r} (Section 5.1)"
    )


def test_ac44_every_tracked_version_field_equals_the_project_version() -> None:
    expected = _pyproject()["project"]["version"]
    fields = _tracked_version_fields()
    covered = {field.path for field in fields}
    required = {"pyproject.toml", "uv.lock", *PLUGIN_VERSION_FIELD_COUNTS}
    assert required <= covered, f"no version field was read from {sorted(required - covered)}"
    wrong = [
        f"{field.path} {field.field} is {field.value}, expected {expected} ([project].version)"
        for field in fields
        if field.value != expected
    ]
    assert not wrong, "\n".join(wrong)


@pytest.mark.parametrize(("path", "count"), list(PLUGIN_VERSION_FIELD_COUNTS.items()))
def test_ac44_psr_rewrites_exactly_the_version_fields_of_each_plugin_manifest(path: str, count: int) -> None:
    found = _psr_version_matches(_read_text(path))
    assert len(found) == count, (
        f"PSR's `version` pattern matches {len(found)} places in {path}, expected the {count} `version` fields "
        "(Section 1.5); free text such as `version 1.2.3` in it would be rewritten by every release (S9)"
    )
    assert len(_version_variable_matches(REPO_ROOT / path, "version")) == count, (
        f"{path} does not hold {count} `version` fields that the contract test reads"
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"version": "1.2.3"}\n', ["1.2.3"]),
        ('{"metadata": {"version": "1.2.3"}, "plugins": [{"version": "4.5.6"}]}\n', ["1.2.3", "4.5.6"]),
        ('{"description": "needs version 1.2.3 or later"}\n', ["1.2.3"]),
        ('{"description": "the version: 1.2.3 plugin"}\n', ["1.2.3"]),
        ('{"description": "the version of the plugin"}\n', []),
        ('{"description": "pre-version 1.2.3"}\n', []),
        ('{"other_version": "1.2.3"}\n', []),
        ('{"version": "latest"}\n', []),
    ],
)
def test_the_psr_pattern_finds_every_place_a_release_would_rewrite_and_no_other(text: str, expected: list[str]) -> None:
    assert _psr_version_matches(text) == expected


def test_ac69_readme_open_github_issues_link_is_this_repository() -> None:
    links = re.findall(rf"\[{README_ISSUES_LINK_TEXT}\]\((?P<target>[^)\s]+)\)", _read_text("README.md"))
    assert links == [README_ISSUES_LINK], (
        f"README.md `{README_ISSUES_LINK_TEXT}` links are {links}, expected exactly [{README_ISSUES_LINK}]"
    )


def test_ac69_readme_holds_no_old_issues_path_in_any_form() -> None:
    # A plain substring check: it also finds an autolink, a bare URL and an HTML anchor, which no link parser would.
    assert OLD_ISSUES_PATH not in _read_text("README.md"), f"README.md still holds {OLD_ISSUES_PATH}"


def test_releasing_doc_lists_the_four_plugin_manifests_as_tracked_files() -> None:
    section = _doc_section(RELEASING_DOC, RELEASE_SECTION, "Tracked files")
    missing = [path for path in PLUGIN_VERSION_FIELD_COUNTS if f"`{path}`" not in section]
    assert not missing, f"`Tracked files` does not list the plugin manifests {missing}"


def test_releasing_doc_states_the_plugin_lockstep_rule_in_the_tracked_files_section() -> None:
    section = _doc_section(RELEASING_DOC, RELEASE_SECTION, "Tracked files")
    missing = [term for term in LOCKSTEP_DOC_TERMS if term not in section]
    assert not missing, f"`Tracked files` lacks {missing}: the lockstep rule, why users are pinned, how a plugin ships"


def test_releasing_doc_no_longer_says_version_variables_is_unset_or_calls_pr_d_planned() -> None:
    text = _read_text(RELEASING_DOC)
    stale = [phrase for phrase in STALE_PLUGIN_RELEASE_PHRASES if phrase in text]
    assert not stale, f"{RELEASING_DOC} still says {stale}"


def test_releasing_doc_psr_log_dry_run_lists_every_file_that_gets_the_version() -> None:
    section = _doc_section(RELEASING_DOC, RELEASE_SECTION, PSR_LOG_SECTION)
    blocks = re.findall(r"^```[a-z]*\n(.*?)^```", section, re.MULTILINE | re.DOTALL)
    (excerpt,) = [block.splitlines() for block in blocks if NOP_VERSION_PATHS_LINE in block]
    listed = []
    for line in excerpt[excerpt.index(NOP_VERSION_PATHS_LINE) + 1 :]:
        if not line.startswith("    "):
            break
        listed.append(line.strip())
    tracked = release_ops.load_release_config(REPO_ROOT / "pyproject.toml").tracked
    written_by_psr_versions = tracked - {"CHANGELOG.md", "uv.lock"}
    assert sorted(listed) == sorted(written_by_psr_versions), (
        f"the dry-run excerpt lists {listed}, but a release writes the version to {sorted(written_by_psr_versions)}"
    )


def test_releasing_doc_psr_log_names_every_file_the_release_commit_touches() -> None:
    section = _doc_section(RELEASING_DOC, RELEASE_SECTION, PSR_LOG_SECTION)
    (paragraph,) = [text for text in section.split("\n\n") if "annotated tag `0.6.1`" in text]
    tracked = release_ops.load_release_config(REPO_ROOT / "pyproject.toml").tracked
    missing = [path for path in sorted(tracked) if f"`{path}`" not in paragraph]
    assert not missing, f"the paragraph on the release commit does not name {missing}"
    assert len(tracked) == 7, f"the page counts seven files; the release tool tracks {sorted(tracked)}"


def test_releasing_doc_no_longer_describes_the_release_commit_as_three_files_or_only_pyproject() -> None:
    text = _read_text(RELEASING_DOC)
    stale = [phrase for phrase in STALE_RELEASE_COMMIT_PHRASES if phrase in text]
    assert not stale, f"{RELEASING_DOC} still says {stale}"
