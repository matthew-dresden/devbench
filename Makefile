SHELL := /bin/bash
.SHELLFLAGS := -euo pipefail -c
.DEFAULT_GOAL := help
unexport VIRTUAL_ENV

# Test gate settings: docs/testing.md describes each one.
TEST_WORKERS ?= auto
TEST_WORKERS_MAX ?= 18
TEST_BUDGET_SECONDS ?= 300
VALIDATE_JOBS ?= 8
SHARD :=
PYTEST_ARGS ?=

PYTEST_PARALLEL := -n $(TEST_WORKERS) --dist worksteal $(if $(filter auto,$(TEST_WORKERS)),$(if $(TEST_WORKERS_MAX),--maxprocesses $(TEST_WORKERS_MAX)))
PYTEST_BUDGET := --time-budget $(TEST_BUDGET_SECONDS)
PYTEST_SHARD := $(if $(SHARD),--shard $(SHARD))

# make validate and make pre-push-check run their prerequisites concurrently (docs/testing.md).
ifneq ($(filter validate pre-push-check,$(MAKECMDGOALS)),)
ifneq ($(SHARD),)
$(error SHARD runs part of the suite and drops the coverage floor: run make test-coverage SHARD=I/N for each shard, then make test-coverage-combine)
endif
MAKEFLAGS += -j$(VALIDATE_JOBS)
ifneq ($(filter output-sync,$(.FEATURES)),)
MAKEFLAGS += --output-sync=target
endif
endif

.PHONY: help install install-hook-deps install-hooks plugin-install plugin-uninstall lint lint-ruff lint-bandit lint-no-duplicates format format-check typecheck test test-unit test-coverage test-coverage-combine validate clean start start-interactive report report-session pre-commit-check pre-push-check watch watch-live print-gitleaks-version install-gitleaks install-sandbox-runtime print-python-versions print-lowest-python lock-check check-title lint-workflows test-release-tools release-dry-run release-version

## help: Show available targets
help:
	@echo "DevBench -- Make Targets"
	@echo ""
	@grep -E '^## ' $(MAKEFILE_LIST) | sed \
	  -e 's/^## /  /' \
	  -e 's/\(start-interactive:.*\)/\1 [DEVBENCH_WORKSPACE_ROOT, DEVBENCH_CLAUDE_MODEL, DEVBENCH_SAFE_PERMISSIONS]/' \
	  -e 's/\(report-session:.*\)/\1 [SINCE]/' \
	  -e 's/\(watch-live:.*\)/\1 [INTERVAL]/'
	@echo ""

## install: Install runtime and dev dependencies (Python venv + guard-hook runtime deps)
install:
	uv sync --all-extras
	$(MAKE) install-hook-deps

## install-hook-deps: Ensure jq + PyYAML (system python3) for the plugin's PreToolUse guard hooks
install-hook-deps:
	./scripts/install-hook-deps.sh

## install-hooks: Install pre-commit and pre-push git hooks
install-hooks:
	uv run pre-commit install
	uv run pre-commit install --hook-type pre-push

## plugin-install: Register devbench marketplace and install plugin (user scope)
plugin-install:
	claude plugin marketplace add ./plugin --scope user
	claude plugin install devbench --scope user

## plugin-uninstall: Uninstall devbench plugin and remove marketplace
plugin-uninstall:
	claude plugin uninstall devbench
	claude plugin marketplace remove devbench

## lint-ruff: Run ruff linter
lint-ruff:
	uv run --locked ruff check .

## lint-bandit: Run bandit security scan
lint-bandit:
	uv run --locked bandit -r . -ll --exclude ./tests,./.venv

## lint-no-duplicates: Fail if any "* (1).*" leftover-download files exist in the working tree.
## Uses find (not git ls-files) so the guard catches the duplicates even though they are
## .gitignore'd -- the goal is to flag the artifacts in the operator's checkout, not the index.
lint-no-duplicates:
	@dupes=$$(find . \
	  -path './.git' -prune -o \
	  -path './.venv' -prune -o \
	  -path '*/node_modules' -prune -o \
	  -path '*/.terragrunt-cache' -prune -o \
	  -path '*/.terraform' -prune -o \
	  -path '*/__pycache__' -prune -o \
	  -path '*/.pytest_cache' -prune -o \
	  -path '*/.ruff_cache' -prune -o \
	  -path '*/.mypy_cache' -prune -o \
	  -name '* (1)*' -print 2>/dev/null); \
	if [ -n "$$dupes" ]; then \
	  echo "ERROR: '(1)'-suffixed duplicate files found (browser/OS download artifacts):" >&2; \
	  echo "$$dupes" | sed 's/^/  /' >&2; \
	  echo "Delete them and re-run. The canonical, tracked file is the same path without the ' (1)' suffix." >&2; \
	  exit 1; \
	fi

## lint: Run all linters (ruff + bandit + no-duplicates guard)
lint: lint-ruff lint-bandit lint-no-duplicates

## format: Auto-format code with ruff
format:
	uv run ruff format .
	uv run ruff check . --fix

## format-check: Check formatting without modifying files
format-check:
	uv run --locked ruff format --check .

## typecheck: Run mypy type checking
typecheck:
	uv run --locked mypy .

## test-unit: Run unit tests
test-unit:
	uv run --locked pytest tests/ -v --tb=short -q $(PYTEST_PARALLEL) $(PYTEST_BUDGET) $(PYTEST_SHARD) $(PYTEST_ARGS)

## test-coverage: Run tests with coverage report (fails below 98%, without SHARD)
## --cov-precision=2 so the fail-under compares the real value (e.g. 97.70 < 98)
## instead of the default precision=0 which rounds 97.70 -> 98 and never fails.
# A shard writes its own coverage file and neither reports nor enforces a floor; test-coverage-combine does both.
test-coverage: export COVERAGE_FILE := $(if $(SHARD),.coverage.shard.$(subst /,of,$(SHARD)),.coverage.main)
test-coverage:
	uv run --locked pytest tests/ --cov=devbench $(if $(SHARD),--cov-report=,--cov-report=term-missing --cov-fail-under=98 --cov-precision=2) $(PYTEST_PARALLEL) $(PYTEST_BUDGET) $(PYTEST_SHARD) $(PYTEST_ARGS)

## test-coverage-combine: Combine the coverage files of the SHARD runs of test-coverage and enforce the 98% floor
test-coverage-combine:
	uv run --locked coverage combine --data-file=.coverage.main .coverage.shard.*
	uv run --locked coverage report --data-file=.coverage.main --fail-under=98 --precision=2

## test: Run all tests
test: test-unit

## validate: Local gate: the lints, format and type checks, tests with the 98% floor, workflow lint and release tools tests, run together (CI runs more)
validate: lint-ruff lint-bandit lint-no-duplicates format-check typecheck test-coverage lint-workflows test-release-tools
	@echo "All validations passed"

## pre-commit-check: Checks that run on every commit (fast)
pre-commit-check: lint-ruff format-check
	@echo "Pre-commit checks passed"

## pre-push-check: Checks that run before push: the same local gate as validate (CI runs more)
pre-push-check: validate
	@echo "Pre-push checks passed"

## clean: Remove build artifacts
clean:
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .pytest_cache -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .ruff_cache -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .mypy_cache -exec rm -rf {} + 2>/dev/null || true

## start: Run orchestrate skill non-interactively via Claude Agent SDK.
## Auto-restarts on exit code 42 (RUNTIME_DEGRADATION-only NO_ACTIONABLE)
## up to DEVBENCH_MAX_AUTO_RESTARTS attempts (default 3); fails fast after.
start:
	@attempt=1; max=$${DEVBENCH_MAX_AUTO_RESTARTS:-3}; \
	while :; do \
	  rc=0; uv run python -m devbench.cli start || rc=$$?; \
	  if [ "$$rc" -ne 42 ]; then exit "$$rc"; fi; \
	  if [ "$$attempt" -ge "$$max" ]; then \
	    echo "ERROR: orchestrator hit RUNTIME_DEGRADATION restart cap ($$max). Investigate the SDK subprocess Agent-tool loss before re-running." >&2; \
	    exit 1; \
	  fi; \
	  attempt=$$((attempt + 1)); \
	  echo "INFO: orchestrator auto-restart (attempt $$attempt/$$max) after RUNTIME_DEGRADATION exit." >&2; \
	done

## start-interactive: Launch interactive Claude session with devbench plugin loaded
ifeq ($(DEVBENCH_SAFE_PERMISSIONS),1)
start-interactive:
	claude --plugin-dir plugin/devbench
else
start-interactive:
	claude --dangerously-skip-permissions --plugin-dir plugin/devbench
endif

## report: Show backlog progress report (full session)
report:
	uv run python -m devbench.cli report

## report-session: Show progress since a timestamp (e.g. make report-session SINCE=2026-03-05T16:13:00Z)
report-session:
	uv run python -m devbench.cli report "$(SINCE)"

## watch: Show live dashboard of the currently-active orchestration (one-shot)
watch:
	uv run python -m devbench.cli watch

## watch-live: Refresh the activity dashboard every N seconds (default 5; override with INTERVAL=2)
watch-live:
	uv run python -m devbench.cli watch --watch $${INTERVAL:-5}

# Release tooling pins: the single source of truth. Workflows call these targets.
PSR_VERSION := 10.7.0
UVX_EXCLUDE_NEWER := 2026-12-18T00:00:00Z
ACTIONLINT_PY_VERSION := 1.7.12.25
YAMLLINT_VERSION := 1.38.0
PSR := uvx --exclude-newer $(UVX_EXCLUDE_NEWER) --from python-semantic-release==$(PSR_VERSION) semantic-release

## release-dry-run: Show the release python-semantic-release would make next; changes nothing
release-dry-run:
	$(PSR) -v --noop version --no-push --no-vcs-release

## release-version: CI only. Bump version files, write the changelog, commit and tag locally (the release workflow pushes)
release-version:
	$(PSR) -v version --no-push --no-vcs-release

## print-gitleaks-version: Print the pinned gitleaks version (read by the CI secret-scan job)
print-gitleaks-version:
	@uv run --locked --quiet python tools/read_constant.py GITLEAKS_VERSION

GITLEAKS_DEST ?= $(HOME)/.local/bin

## install-gitleaks: Install the pinned gitleaks release into GITLEAKS_DEST (default ~/.local/bin) after verifying its SHA-256
install-gitleaks:
	GITLEAKS_DEST="$(GITLEAKS_DEST)" ./scripts/install-gitleaks.sh

## install-sandbox-runtime: Install the pinned sandbox runtime into .sandbox-runtime with npm (needs node and npm, no sudo)
install-sandbox-runtime:
	@command -v node >/dev/null || { echo "install-sandbox-runtime: node is not on PATH; install Node.js and run this again" >&2; exit 1; }
	@command -v npm >/dev/null || { echo "install-sandbox-runtime: npm is not on PATH; install npm with Node.js and run this again" >&2; exit 1; }
	version="$$(uv run --locked --quiet python tools/read_constant.py SANDBOX_RUNTIME_VERSION)" || exit 1; \
	npm install --no-save --ignore-scripts --no-audit --no-fund --prefix .sandbox-runtime @anthropic-ai/sandbox-runtime@"$$version"

## print-python-versions: Print the supported Python versions declared in pyproject.toml as a JSON list (read by CI)
print-python-versions:
	@uv run --locked --quiet python tools/python_versions.py --format json

## print-lowest-python: Print the lowest supported Python version (the one that runs the coverage gate)
print-lowest-python:
	@uv run --locked --quiet python tools/python_versions.py --format lowest

## lock-check: Fail if uv.lock is out of date with pyproject.toml (uv lock --check)
lock-check:
	uv lock --check

## check-title: Validate a PR title against the conventional-commit rule (TITLE="feat: subject")
# make expands command-line variables when it exports them, so a title holding a make
# function such as $(shell ...) would run during the export. TITLE is therefore unexported
# and its raw text is exported as CHECK_TITLE, which the tool reads with --title-env.
unexport TITLE
check-title: export CHECK_TITLE := $(value TITLE)
check-title:
	python3 tools/conventional_title.py --title-env CHECK_TITLE

## lint-workflows: Lint GitHub workflows with actionlint and yamllint (pinned, run through uvx)
lint-workflows:
	uvx --exclude-newer $(UVX_EXCLUDE_NEWER) --from actionlint-py==$(ACTIONLINT_PY_VERSION) actionlint
	uvx --exclude-newer $(UVX_EXCLUDE_NEWER) yamllint==$(YAMLLINT_VERSION) -s -c .github/yamllint.yml .github

## test-release-tools: Release tooling tests with 100% line and branch coverage of tools/conventional_title.py, tools/release_ops.py, tools/read_constant.py and tools/python_versions.py
test-release-tools: export COVERAGE_FILE := .coverage.tools
test-release-tools:
	uv run --locked pytest tests/unit/test_conventional_title.py tests/unit/test_release_ops.py tests/unit/test_read_constant.py tests/unit/test_python_versions.py tests/unit/test_release_workflows.py \
	  --cov=conventional_title --cov=release_ops --cov=read_constant --cov=python_versions --cov-branch --cov-report=term-missing \
	  --cov-fail-under=100 --cov-precision=2 $(PYTEST_PARALLEL) $(PYTEST_BUDGET) $(PYTEST_ARGS)
