# Releasing and merging to main

A pull request into `main` carries a conventional title, runs fourteen checks that will be required once the operator applies step G-2, is merged by dispatching the `merge-to-main` workflow, and builds on a pinned toolchain. This page states the title rule, says how to merge and what to do when the gate refuses, lists the checks and the operator steps that put them in force, and names the place where each toolchain pin lives. No release automation runs yet. Secret scanning has its own page: [secret-scanning.md](secret-scanning.md).

## The PR title rule

The `merge-to-main` workflow uses the title of a pull request into `main` as the squash commit subject, followed by ` (#<n>)`. Until the operator applies step G-13, a person can still merge by hand in the web UI, and whoever does so types that subject (GitHub defaults to the commit's own title for a pull request with one commit). The `PR title` check validates the pull request title only, against the grammar below, and prints the bump it selects. A pull request into an `epic/*` branch gets no such check, so devbench task titles such as `E2-F1-S1-T1: Push checkpoints` stay valid there.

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
- The subject must not start with `BREAKING CHANGE:` or `BREAKING-CHANGE:`. python-semantic-release, the planned reader of the squash subject, reads a subject that starts that way as a breaking change whatever the type, so the next release would be a MAJOR one while the `PR title` check printed another bump. Mark a breaking change with `!` before the colon. `chore: BREAKING CHANGE: drop v1` is rejected. `chore!: drop v1` is accepted, and so is `fix: x BREAKING CHANGE: y`.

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

> **Warning: a `!` title selects the next MAJOR version.** A breaking change bumps MAJOR even while the major version is 0, so once the release automation exists, the first merge whose title carries `!` will release 1.0.0 from any 0.x version. `feat` and `fix` titles stay on 0.x. Put `!` in an epic's title only when that epic is meant to release 1.0.0. The `PR title` check prints `bump: breaking` for such a title, so you see it before you merge.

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

## Merging into main

The `merge-to-main` workflow merges a pull request into `main`. Dispatch it from `main`, with the pull request number:

```console
$ gh workflow run merge-to-main.yml -f pr=12
$ gh run watch "$(gh run list --workflow merge-to-main.yml --limit 1 --json databaseId --jq '.[0].databaseId')"
...
merged PR #12 as 1f2e3d4: feat(push-safety): push checkpoints and keep work durable (#12)
```

The workflow has two inputs:

- `pr` is the number of the pull request. It is required.
- `dry_run` is a boolean that defaults to `false`. With `-f dry_run=true` the gate runs every check, prints the commit it would make and stops without merging.

```console
$ gh workflow run merge-to-main.yml -f pr=12 -f dry_run=true
...
dry run: would merge PR #12 as: feat(push-safety): push checkpoints and keep work durable (#12)
```

The gate merges only a pull request that is open, not a draft, based on `main`, titled as a conventional commit (the title alone and the final subject), green on every check that `main-protection` requires and on one `Tests (Python X.Y)` per Python version that `pyproject.toml` declares at the pull request head, and free of conflicts. It then squash-merges. The commit subject is `<PR title> (#<n>)` and the body is `Merged by the merge-to-main workflow: <run url>`. The merge names the head commit the gate verified, so a commit pushed during the run makes GitHub refuse the merge and the gate asks you to dispatch again.

The gate prints `ok <check>` for each check it passes and one line for the first check that fails. Under GitHub Actions a refusal is also an `::error::<id> <message>` annotation. Look the id up in [Troubleshooting by message id](#troubleshooting-by-message-id). This refusal came from a dry run:

```console
$ gh workflow run merge-to-main.yml -f pr=7 -f dry_run=true
$ gh run view --log "$(gh run list --workflow merge-to-main.yml --limit 1 --json databaseId --jq '.[0].databaseId')" | tail -4
required checks are not green on 4e5f6a7: Tests (Python 3.13): failure; PR title: missing
::error::E-GATE-06 required checks are not green on 4e5f6a7: Tests (Python 3.13): failure; PR title: missing
```

Runs share the concurrency group `main-writer` and queue one at a time. GitHub keeps one pending run per group, so a second queued dispatch cancels an older pending one: dispatch again. A dispatch from a ref other than `main` is refused by environment `release` before any step runs.

The workflow can merge only with the release App's token. Until the operator applies step G-13, which creates the `main-merge-gate` ruleset after the pull request that adds this workflow has merged, a person can still merge by hand. After step G-13, [Break-glass](#break-glass) is the only way to do that.

## Break-glass

Use this only in an emergency, when the `merge-to-main` workflow cannot merge. Once the operator has applied step G-13, the `main-merge-gate` ruleset is what stops a person merging by hand, so the procedure turns it off for one merge:

1. Settings, Rules, `main-merge-gate`: set Enforcement to Disabled.
2. Merge with "Squash and merge". Set the commit title to exactly `<valid conventional title> (#<n>)` and clear the description box.
3. Set `main-merge-gate` back to Active at once.
4. The release automation, which is still planned, will read the squash subject from `main`. A valid title will release as usual. A title that is not valid will give a warning, and the next releasable merge will release the change. Nothing releases from `main` yet.
5. Record the break-glass merge in the pull request as a comment.

If step 3 is forgotten, `main-merge-gate` stays off and humans can merge by hand. Run step G-14 after every break-glass merge and again from time to time. This command lists the enforcement of every ruleset, and `main-merge-gate` must show as `active`:

```console
$ gh api repos/matthew-dresden/devbench/rulesets --jq '.[] | {name, enforcement}'
```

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

These steps put the checks in force. `PR A` is the pull request that introduced the checks on this page, and `PR B` the pull request that added the merge gate (the `merge-to-main` workflow and `tools/release_ops.py merge`). Steps [G-18](secret-scanning.md#generic-pattern-scanning-g-18) and [G-19](secret-scanning.md#baseline-scan-g-19), which cover secret scanning, are in `secret-scanning.md`.

| Step | When | Action | Verify |
|---|---|---|---|
| G-1 | after PR A | open any PR into `main` | it shows `PR title`, `Workflow lint`, `Release tools tests`, `Secret scan (gitleaks)`, `Lockfile up to date`, `Python versions`, and `Tests (Python 3.12)` to `Tests (Python 3.14)` |
| G-2 | after PR A | Settings, Rules, `main-protection`: add "Require status checks to pass" with the fourteen contexts listed above (one `Tests (Python X.Y)` per declared version; `Tests + coverage (>=98%)` is gone), source GitHub Actions, "require branches to be up to date" off | `gh api repos/matthew-dresden/devbench/rulesets/22650031 --jq '.rules[].type'` includes `required_status_checks` |
| G-3 | after PR A | same ruleset, pull request rule: allowed merge methods = Squash only | `.rules[] \| select(.type=="pull_request") \| .parameters.allowed_merge_methods` is `["squash"]` |
| G-4 | before PR B | personal Settings, Developer settings, GitHub Apps, New GitHub App: the values in [The release App and the rulesets](#the-release-app-and-the-rulesets) (webhook Active unchecked; "Only on this account") | the App page lists the permissions in that section |
| G-5 | before PR B | on the App page: copy the Client ID; "Generate a private key" (downloads a PEM, so save it outside any git work tree) | a PEM file exists locally; nothing else stores it |
| G-6 | before PR B | "Install App", Only select repositories, `matthew-dresden/devbench` | on the App's "Install App" page, only this repository is selected (the installation API needs App authentication, so the UI is the check) |
| G-7 | before PR B | repo Settings, Environments, New environment `release`; Deployment branches and tags: Selected, add `main`; no reviewers | `gh api repos/matthew-dresden/devbench/environments/release --jq '.deployment_branch_policy'` shows custom branch policies |
| G-8 | before PR B | `gh secret set RELEASE_APP_PRIVATE_KEY --env release --repo matthew-dresden/devbench < <pem-path>` and `gh variable set RELEASE_APP_CLIENT_ID --env release --repo matthew-dresden/devbench --body <client-id>`; then move the PEM into the operator's password manager and delete the local file | `gh secret list --env release --repo matthew-dresden/devbench` lists the name only |
| G-9 | before PR B | `main-protection`, Bypass list, Add bypass, the App, "Always allow" | `.bypass_actors` lists `Integration` with `bypass_mode: always` |
| G-10 | before PR B | new tag ruleset `release-tags` as described in [The release App and the rulesets](#the-release-app-and-the-rulesets) | `gh api repos/matthew-dresden/devbench/rulesets --jq '.[].name'` lists it |
| G-11 | merge PR B | web UI "Squash and merge"; confirm the title box reads exactly `<PR B title> (#<n>)`; clear the description | `git log -1 --format=%s origin/main` equals that title |
| G-12 | after PR B | `gh workflow run merge-to-main.yml -f pr=<any open PR into main> -f dry_run=true` | run is green or refuses with a listed reason; proves the token, environment and rule reads |
| G-13 | after PR B | new branch ruleset `main-merge-gate` as described in [The release App and the rulesets](#the-release-app-and-the-rulesets) | listed and `active` |
| G-14 | after G-13, and after any break-glass | on a scratch pull request that you accept merging if the rule is not in force: try "Squash and merge" on an open PR into `main`; run `gh pr merge <n> --squash` | UI "Merging is blocked"; CLI "Cannot update this protected ref" |
| G-15 | after G-13 | compare the three rulesets (`main-protection`, `main-merge-gate`, `release-tags`) with [The release App and the rulesets](#the-release-app-and-the-rulesets) | only the documented differences (ids, timestamps) |
| G-20 | before PR A merges | on each machine that runs `make` or devbench in this repository: `uv --version`. If it is not `0.13.12`, install exactly that version (standalone installs: `uv self update 0.13.12`; otherwise the standalone installer for 0.13.12, first on `PATH`). On a Homebrew install already at 0.13.12, run `brew pin uv` so `brew upgrade` cannot move past the pin | `uv --version` prints `uv 0.13.12`; in a scratch clone of the PR A branch, `uv sync --locked` succeeds. If it fails, do not merge PR A until it passes |
| G-21 | whenever a PR changes the `Programming Language :: Python :: 3.N` classifiers, before dispatching its merge | add or remove the matching `Tests (Python X.Y)` contexts in `main-protection` (Settings, Rules), integration GitHub Actions | `gh api repos/matthew-dresden/devbench/rules/branches/main` lists exactly one `Tests (Python X.Y)` per declared version; the gate prints no W-GATE-01 |

## The release App and the rulesets

The merge gate and the planned release automation act as one GitHub App, so that one identity can update `main`. These tables are the target state that steps G-4 to G-10, G-13 and G-15 reach.

| Item | Value |
|---|---|
| App name | `devbench-release`, a new App dedicated to devbench; if the name is taken, any globally unique name works, because workflows read the slug at run time |
| App homepage | `https://github.com/matthew-dresden/devbench` |
| Webhook | inactive |
| Repository permissions | Contents: Read and write; Pull requests: Read and write; Workflows: Read and write; Checks: Read-only; Metadata: Read-only |
| Where it can be installed | only on this account; installed on `matthew-dresden/devbench` only |
| Environment | `release`; deployment branches and tags: selected, `main` only; no required reviewers; no wait timer |
| Environment secret | `RELEASE_APP_PRIVATE_KEY`: full PEM text |
| Environment variable | `RELEASE_APP_CLIENT_ID`: the App's client ID |

Three rulesets protect the refs the App writes. The `main-merge-gate` ruleset is separate from `main-protection` so that [Break-glass](#break-glass) can turn it off without turning off the required checks or the deletion and force-push protection.

- `main-protection` (id `22650031`) requires the fourteen contexts in [Required checks](#required-checks), each from the GitHub Actions app (integration id `15368`, so a status from any other app cannot satisfy a check), allows squash merges only, and lists the App as a bypass actor with "Always allow". The `CodeQL` results check is deliberately not required. Steps G-2, G-3 and G-9 apply these changes.
- `main-merge-gate` is the branch ruleset that stops anyone but the App updating `main`. It is created after the pull request that adds the merge workflow has merged (step G-13), because it would block that pull request's own merge. Merging a pull request is an update of `main`, so a person then sees "Merging is blocked" in the web UI and `Cannot update this protected ref` from the REST API.
- `release-tags` is the tag ruleset that lets only the App create, update or delete a version tag (step G-10).

The two new rulesets, as the REST API takes them (`<release App id>` is the App's numeric id):

```json
{
  "name": "main-merge-gate",
  "target": "branch",
  "enforcement": "active",
  "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
  "bypass_actors": [
    {"actor_type": "Integration", "actor_id": "<release App id>", "bypass_mode": "always"}
  ],
  "rules": [{"type": "update", "parameters": {"update_allows_fetch_and_merge": false}}]
}
```

```json
{
  "name": "release-tags",
  "target": "tag",
  "enforcement": "active",
  "conditions": {"ref_name": {"include": ["refs/tags/*"], "exclude": []}},
  "bypass_actors": [
    {"actor_type": "Integration", "actor_id": "<release App id>", "bypass_mode": "always"}
  ],
  "rules": [{"type": "creation"}, {"type": "update"}, {"type": "deletion"}]
}
```

If the key or the client id is missing, the token step fails, the run goes red and `main` is unchanged. If the App is missing from the `main-protection` bypass list, the merge is rejected (E-GATE-10). If the required checks are removed from `main-protection`, the gate refuses (E-GATE-07).

## Troubleshooting by message id

Every refusal or failure of the merge gate has an id. Placeholders such as `<n>` stand for values the gate fills in. The exit code is the one `tools/release_ops.py merge` returns: 1 refused before any write, 3 configuration error, 4 GitHub rejected the merge or an API call failed, 5 merged but the commit subject is wrong. Two cases need care. A job summary that cannot be written exits 3 when everything else succeeded, and after a real merge the pull request is already merged, so do not dispatch again. A merge request that times out shows as `HTTP 0` with `request failed: <reason>` and exits 4, and the merge may or may not have happened, so check the pull request before you dispatch again.

| ID | Message | Exit | Cause and fix |
|---|---|---|---|
| E-GATE-01 | `PR #<n> not found in <repo>` | 1 | The number is wrong, or the pull request is in another repository. Check `-f pr=`. |
| E-GATE-02 | `PR #<n> is <state>; only open PRs can be merged` | 1 | `<state>` is `closed` or `merged`. Reopen the pull request if it closed by mistake; if it merged, there is nothing to do. |
| E-GATE-03 | `PR #<n> is a draft; mark it ready for review first` | 1 | Mark the pull request ready for review and dispatch again. |
| E-GATE-04 | `PR #<n> targets <actual>; this gate merges only into <base>` | 1 | Change the pull request base to `main`. |
| E-GATE-05 | `PR #<n> title is not a conventional commit: <reason>` | 1 | The reason is the one the `PR title` check gives, for the title and for the final subject `<title> (#<n>)`. Edit the title and dispatch again. |
| E-GATE-06 | `required checks are not green on <sha7>: <context>: <state>; ...` | 1 | Each context that is not green, with its state: a conclusion other than `success`, `neutral` or `skipped`, the status `queued` or `in_progress`, or `missing` when the check never reported. Wait for CI or fix the failure, then dispatch again. Never make a path-filtered job required, because it can stay `missing`. |
| E-GATE-07 | `the <base> ruleset requires no status checks; refusing to merge (configuration drift, see docs/releasing.md)` | 1 | `main-protection` lost its required status checks. Restore them as step G-2 says. |
| E-GATE-08 | `PR #<n> has merge conflicts with <base>` | 1 | Merge or rebase `main` into the branch, resolve the conflicts, wait for CI and dispatch again. |
| E-GATE-09 | `GitHub has not computed mergeability for PR #<n> after 5 attempts; dispatch again` | 1 | GitHub computes mergeability lazily. Dispatch again. |
| E-GATE-10 | `merge rejected by GitHub (HTTP <status>): <message>` | 4 | HTTP 405: the App is missing from the `main-protection` bypass list (step G-9) or lacks a permission. HTTP 422: GitHub refused this merge, and `<message>` says why. |
| E-GATE-11 | `head of PR #<n> changed after checks were verified; dispatch again after CI finishes` | 4 | A commit was pushed while the gate ran. Wait for CI on the new head and dispatch again. |
| E-GATE-12 | `merged commit <sha7> has subject "<actual>", expected "<expected>"` | 5 | An alarm: the merge happened and the commit is on `main`, with a subject other than the one the gate set. Do not dispatch again. Inspect the commit and the repository's squash merge settings. |
| E-GATE-13 | `GH_TOKEN is not set` | 3 | The workflow takes the token from the App token step. When you run the tool by hand, export `GH_TOKEN` first. |
| E-GATE-14 | `GitHub API error (HTTP <status>) on <METHOD> <path>: <message>` | 4 | A GitHub call failed for a reason the gate does not name. 401 and 403 point at the App token or its permissions, and 5xx at GitHub. `HTTP 0` means the request got no answer. Dispatch again later, except after a merge request that timed out (see above). |
| E-GATE-15 | `cannot derive the Python test checks from pyproject.toml at <sha7>: <reason>` | 1 | A 404 for `pyproject.toml` at the pull request head, a response that is not a file with base64 UTF-8 content, a file that is not valid TOML, or `Programming Language :: Python :: 3.N` classifiers that do not give a list of versions. Fix the file in the pull request. Any other HTTP failure while reading the file gives E-GATE-14 and exits 4. |
| W-GATE-01 | `required check "<context>" is declared in pyproject.toml but missing from the <base> ruleset; the gate requires it anyway; add it (docs/releasing.md)` | unchanged | A pull request changed the Python classifiers. The run goes on, and the context is required anyway. Add it to `main-protection` as step G-21 says. |

Two configuration errors carry no id and exit 3. A rules failure prints the `E-TITLE-2x` error that `tools/conventional_title.py` prints. A `GITHUB_API_URL` that is not an https URL with a host prints `config error: GITHUB_API_URL must be an https URL with a host, got <value>`.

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

Dependabot opens a weekly pull request that moves the action pins (`.github/dependabot.yml`). It covers GitHub Actions only, groups every action into one pull request, and types it `ci(deps):`, and it rewrites each SHA and its `# vX.Y.Z` comment together. The pull request runs every check and the operator merges it through `merge-to-main` like any other. A `ci` change releases nothing. Python dependencies are not Dependabot's here, because its bundled uv cannot satisfy the exact `[tool.uv] required-version` pin.

### Linters

The `Makefile` is the single source for the actionlint pin (`ACTIONLINT_PY_VERSION`), the yamllint pin (`YAMLLINT_VERSION`) and the date that freezes their transitive dependencies (`UVX_EXCLUDE_NEWER`). This page names the variables and leaves the values to the `Makefile`. A bump is one pull request typed `ci: ...` that changes those lines.

### gitleaks

`GITLEAKS_VERSION` and `GITLEAKS_COMMIT` in `src/devbench/constants.py` hold the gitleaks pin. [secret-scanning.md](secret-scanning.md#pin-rule-and-bump-procedure) gives the pin rule and the bump procedure.
