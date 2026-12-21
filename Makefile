SHELL := /bin/bash
.SHELLFLAGS := -euo pipefail -c
.DEFAULT_GOAL := help
unexport VIRTUAL_ENV

.PHONY: help install install-hook-deps install-hooks plugin-install plugin-uninstall lint lint-ruff lint-bandit lint-no-duplicates format format-check typecheck test test-unit test-coverage validate clean start start-interactive report report-session pre-commit-check pre-push-check watch watch-live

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
	uv run ruff check .

## lint-bandit: Run bandit security scan
lint-bandit:
	uv run bandit -r . -ll --exclude ./tests,./.venv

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
	uv run ruff format --check .

## typecheck: Run mypy type checking
typecheck:
	uv run mypy .

## test-unit: Run unit tests
test-unit:
	uv run pytest tests/ -v --tb=short -q

## test-coverage: Run tests with coverage report (fails below 98%)
## --cov-precision=2 so the fail-under compares the real value (e.g. 97.70 < 98)
## instead of the default precision=0 which rounds 97.70 -> 98 and never fails.
test-coverage:
	uv run pytest tests/ --cov=devbench --cov-report=term-missing --cov-fail-under=98 --cov-precision=2

## test: Run all tests
test: test-unit

## validate: Full validation (all checks -- identical to CI and pre-push)
validate: lint-ruff lint-bandit lint-no-duplicates format-check typecheck test-coverage
	@echo "All validations passed"

## pre-commit-check: Checks that run on every commit (fast)
pre-commit-check: lint-ruff format-check
	@echo "Pre-commit checks passed"

## pre-push-check: Checks that run before push (full -- identical to CI)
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
