# Releasing and merging to main

A pull request into `main` carries a conventional title, runs fourteen checks that will be required once the operator applies step G-2, and builds on a pinned toolchain. This page states the title rule, lists the checks with the operator steps that put them in force, and names the place where each toolchain pin lives. No release automation runs yet. Secret scanning has its own page: [secret-scanning.md](secret-scanning.md).

## The PR title rule

The planned merge gate will use the title of a pull request into `main` as the squash commit subject. Until it exists, whoever merges types that subject (GitHub defaults to the commit's own title for a pull request with one commit). The `PR title` check validates the pull request title only, against the grammar below, and prints the bump it selects. A pull request into an `epic/*` branch gets no such check, so devbench task titles such as `E2-F1-S1-T1: Push checkpoints` stay valid there.

### Grammar

```text
<type>[(<scope>)][!]: <subject>
```

- `<type>` is one of the eleven types in the table below, in lowercase.
- `<scope>` is optional and matches `[a-z0-9][a-z0-9._/,-]*`. Commas separate several scopes, as in `fix(orchestrate,proposal): repair recovery`.
- `!` is optional and marks a breaking change.
- A colon and one space follow, then the subject. The subject starts and ends with a character that is not whitespace.
- The title holds at most 100 characters and no control character (newline, tab or any other).
- With a scope, the subject must not contain `)` followed by `:` or `!:` and whitespace. python-semantic-release, the planned reader of the squash subject, ends the scope at the last such `)`, so it would read a different scope and a different breaking marker than this rule does. `fix(api): handle retry (v2): again` is rejected. `fix(api): handle retry (v2) again` is accepted.

### Type to bump

The `PR title` check prints the bump below for a valid title. Nothing releases from `main` yet. The planned release automation will read the same bump from the squash commit subject, so the table also shows the version it will produce.

| Title type | Bump | Next version from 0.6.0 | Next version from 1.4.2 |
|---|---|---|---|
| `feat` | minor | 0.7.0 | 1.5.0 |
| `fix`, `perf`, `revert` | patch | 0.6.1 | 1.4.3 |
| any type with `!` | breaking (MAJOR) | **1.0.0** | 2.0.0 |
| `build`, `chore`, `ci`, `docs`, `refactor`, `style`, `test` | none | no release | no release |
| several merges since the last tag | the highest bump among them | `fix` plus `feat` gives 0.7.0 | 1.5.0 |

`pyproject.toml` is authoritative for the type list: `allowed_tags`, `minor_tags` and `patch_tags` under `[tool.semantic_release.commit_parser_options]`. This page shows the list once, in the table.

> **Warning: a `!` title selects the next MAJOR version.** A breaking change bumps MAJOR even while the major version is 0, so once the planned merge gate and release automation exist, the first merge whose title carries `!` will release 1.0.0 from any 0.x version. `feat` and `fix` titles stay on 0.x. Put `!` in an epic's title only when that epic is meant to release 1.0.0. The `PR title` check prints `bump: breaking` for such a title, so you see it before you merge.

### Check a title before you open the pull request

```console
$ make check-title TITLE="feat(release): add merge gate"
python3 tools/conventional_title.py --title-env CHECK_TITLE
valid: feat(release): add merge gate
bump: minor
```

The target runs `python3 tools/conventional_title.py` directly, without `uv`. The tool imports `tomllib`, so `python3` must be 3.11 or newer, and the stock macOS `python3` may be older.

The target reads the title as data. make exports the raw `TITLE` text as `CHECK_TITLE`, and the tool reads it with `--title-env`, so no shell and no make function ever evaluates the title. An unset or empty `TITLE` is the empty-title error.

The tool exits with:

- 0 when the title is valid.
- 1 when the title is invalid. It prints the reason, an `expected:` line and an `allowed types:` line on stderr. `make` reports that failure as its own exit status 2 (`make: *** [check-title] Error 1`).
- 2 for a usage error, or when `--title-env` names an unset variable.
- 3 for a config error: `pyproject.toml` is missing, unreadable or not valid TOML (a parser limit such as nesting that is too deep counts), or its rules are missing or malformed. A valid title also exits 3 when the tool cannot append its verdict to the file that `GITHUB_STEP_SUMMARY` names. An invalid title still exits 1 in that case.

## Required checks

The `main-protection` ruleset requires these fourteen contexts from the GitHub Actions app once the operator applies step G-2 below. Every context except `PR title` runs on each pull request whatever its base branch. `PR title` runs for pull requests into `main` only.

| Context | What it checks |
|---|---|
| `Lint (ruff)` | the ruff lint rules |
| `Lint (bandit)` | the bandit security lint |
| `Lint (no duplicates)` | no leftover-download files named like `* (1)*` in the working tree |
| `Format check` | the ruff format check |
| `Type check (mypy)` | mypy |
| `Tests (Python 3.12)` | the suite on that Python version; the lowest declared version also enforces the 98% coverage gate |
| `Tests (Python 3.13)` | the suite on that Python version |
| `Tests (Python 3.14)` | the suite on that Python version |
| `Analyze (python)` | CodeQL |
| `Workflow lint` | `make lint-workflows`: actionlint over `.github/workflows` (its default) and yamllint over `.github` |
| `Release tools tests` | `make test-release-tools`: 100% line and branch coverage of the `tools/` modules that the target names |
| `Secret scan (gitleaks)` | gitleaks over the pull request's commits, within the limit that [secret-scanning.md](secret-scanning.md#the-ci-job) states |
| `Lockfile up to date` | `make lock-check`: `uv.lock` matches `pyproject.toml` |
| `PR title` | the title rule above |

The three `Tests (Python 3.N)` contexts follow the `Programming Language :: Python :: 3.N` classifiers in `pyproject.toml`: one context per declared version.

### Why every CI install is `--locked`

`Lockfile up to date` runs `uv lock --check` and fails when `uv.lock` no longer matches `pyproject.toml`. `uv.lock` records every requirement's specifier, so any edit to a requirement fails the check: a dependency added or removed, or a specifier changed, even a loosening that still admits the locked version. Every `uv sync` that CI runs carries `--locked`, so a job installs the versions `uv.lock` records and fails when the lock is stale. CI never resolves a newer version, so the version CI tests is the version a contributor installs.

A stale lock fails `Lockfile up to date` and every locked install together. To fix it, run `uv lock`, which keeps each locked version that the new specifiers still admit, and commit `uv.lock` together with the `pyproject.toml` change. Then run `make validate`.

Upgrading dependencies on purpose is a separate procedure. It belongs to spec 3's dependency doc, and this page does not repeat it.

### Operator steps

These steps put the checks in force. `PR A` is the pull request that introduced the checks on this page. Steps [G-18](secret-scanning.md#generic-pattern-scanning-g-18) and [G-19](secret-scanning.md#baseline-scan-g-19), which cover secret scanning, are in `secret-scanning.md`.

| Step | When | Action | Verify |
|---|---|---|---|
| G-1 | after PR A | open any PR into `main` | it shows `PR title`, `Workflow lint`, `Release tools tests`, `Secret scan (gitleaks)`, `Lockfile up to date`, `Python versions`, and `Tests (Python 3.12)` to `Tests (Python 3.14)` |
| G-2 | after PR A | Settings, Rules, `main-protection`: add "Require status checks to pass" with the fourteen contexts listed above (one `Tests (Python X.Y)` per declared version; `Tests + coverage (>=98%)` is gone), source GitHub Actions, "require branches to be up to date" off | `gh api repos/matthew-dresden/devbench/rulesets/22650031 --jq '.rules[].type'` includes `required_status_checks` |
| G-3 | after PR A | same ruleset, pull request rule: allowed merge methods = Squash only | `.rules[] \| select(.type=="pull_request") \| .parameters.allowed_merge_methods` is `["squash"]` |
| G-20 | before PR A merges | on each machine that runs `make` or devbench in this repository: `uv --version`. If it is not `0.13.12`, install exactly that version (standalone installs: `uv self update 0.13.12`; otherwise the standalone installer for 0.13.12, first on `PATH`). On a Homebrew install already at 0.13.12, run `brew pin uv` so `brew upgrade` cannot move past the pin | `uv --version` prints `uv 0.13.12`; in a scratch clone of the PR A branch, `uv sync --locked` succeeds. If it fails, do not merge PR A until it passes |

## Toolchain pins

### uv

The `[tool.uv] required-version` key in `pyproject.toml` holds the one uv pin. Two things read it:

- Every `astral-sh/setup-uv` step in a workflow reads it with `version-file: pyproject.toml` and requires a bundled checksum for that version.
- `uv run`, `uv sync` and `uv lock` refuse to run in this repository under any other version (`uvx`, `uv tool` and `uv self` ignore the pin).

A uv bump is one pull request, typed `build: bump uv to <X.Y.Z>`, that changes that line and the version that `README.md` ("Try it now") and `docs/zero-to-ready.md` (the prerequisites table) name; `make test-release-tools` fails until they match. If the pinned `setup-uv` does not yet bundle a checksum for the new version, bump `setup-uv` first.

To install the pinned version, take `<X.Y.Z>` from `required-version` (the number after `==`) and use one of these:

- If uv came from the standalone installer: `uv self update <X.Y.Z>`.
- For any other install, run the standalone installer for that version, with that uv first on `PATH`:

  ```console
  $ curl -LsSf https://astral.sh/uv/<X.Y.Z>/install.sh | sh
  PS> powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/<X.Y.Z>/install.ps1 | iex"
  ```

  The first line is for macOS and Linux, the second for Windows.

Step G-20 above is the per-machine check, including `brew pin uv` for a Homebrew install.

Both outputs below were captured while the pin was `==0.13.12`. A later pin changes the version numbers in them.

Any other uv version stops with an error that names the required version. Captured by running `uvx --from uv==0.14.0 uv sync --locked` in a copy of the repository (exit code 2, on stderr):

```text
error: Required uv version `==0.13.12` does not match the running version `0.14.0`. Update `uv` by running `uv self update 0.13.12`.
```

A stale lock stops `uv lock --check` with exit code 1. Captured after adding `pyyaml>=6.0.5` to `[project].dependencies` in `pyproject.toml` and leaving `uv.lock` alone (on stderr; the first two lines vary with the machine and the lock):

```text
Using CPython 3.12.16
Resolved 75 packages in 253ms
error: The lockfile at `uv.lock` needs to be updated, but `--check` was provided.
  cause: Requirements for `devbench==0.6.0` differ; added: pyyaml>=6.0.5

hint: To update the lockfile, run `uv lock`.
```

`uv sync --locked` fails in the same state with the same `cause:` and `hint:` lines, and `--locked` in place of `--check` in the error line.

#### Pin uv in a VS Code devcontainer

A devcontainer builds its tools into the container, so pin the version there and everyone who opens the repository in it gets the same uv. Take `<X.Y.Z>` from `required-version` as above, and use one of these:

- Build the container from a Dockerfile (the `build.dockerfile` property of `devcontainer.json`) and copy uv from the Astral image whose tag is the version:

  ```dockerfile
  COPY --from=ghcr.io/astral-sh/uv:<X.Y.Z> /uv /uvx /bin/
  ```

- Without a Dockerfile, run the standalone installer for that version once, when the container is created. The `postCreateCommand` string runs in a shell, as the remote user (`remoteUser`, which defaults to the container's user), so the pipe works:

  ```json
  "postCreateCommand": "curl -LsSf https://astral.sh/uv/<X.Y.Z>/install.sh | sh"
  ```

  The image needs `curl` and `ca-certificates`. The installer puts uv in the first of `$XDG_BIN_HOME`, `$XDG_DATA_HOME/../bin` and `~/.local/bin` that applies (`UV_INSTALL_DIR` overrides it), so make that directory first on `PATH`.

Either way, `uv --version` in a terminal inside the container must print a line that starts with `uv <X.Y.Z>`.

### GitHub Actions

Every `uses:` line in every workflow pins a full 40-character commit SHA and ends with a `# vX.Y.Z` comment that names the release the SHA belongs to. `actions/checkout` and `astral-sh/setup-uv` use one SHA across all workflows, and the two `github/codeql-action` steps share one. To move a pin, replace the SHA and its comment together.

### Linters

The `Makefile` is the single source for the actionlint pin (`ACTIONLINT_PY_VERSION`), the yamllint pin (`YAMLLINT_VERSION`) and the date that freezes their transitive dependencies (`UVX_EXCLUDE_NEWER`). This page names the variables and leaves the values to the `Makefile`. A bump is one pull request typed `ci: ...` that changes those lines.

### gitleaks

`GITLEAKS_VERSION` and `GITLEAKS_COMMIT` in `src/devbench/constants.py` hold the gitleaks pin. [secret-scanning.md](secret-scanning.md#pin-rule-and-bump-procedure) gives the pin rule and the bump procedure.
