# Releasing and merging to main

A pull request into `main` carries a conventional title, runs fourteen checks that will be required once the operator applies step G-2, is merged by dispatching the `merge-to-main` workflow, is released by the `release` workflow when it lands, and builds on a pinned toolchain. This page states the title rule, says how to merge and what to do when the gate refuses, says what a release does and how to recover when one fails, lists the checks and the operator steps that put them in force, and names the place where each toolchain pin lives. Secret scanning has its own page: [secret-scanning.md](secret-scanning.md).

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
- With a scope, the subject must not contain `)` followed by `:` or `!:` and whitespace. python-semantic-release, the reader of the squash subject, ends the scope at the last such `)`, so it would read a different scope and a different breaking marker than this rule does. `fix(api): handle retry (v2): again` is rejected. `fix(api): handle retry (v2) again` is accepted.
- The subject must not start with `BREAKING CHANGE:` or `BREAKING-CHANGE:`. python-semantic-release, the reader of the squash subject, reads a subject that starts that way as a breaking change whatever the type, so the next release would be a MAJOR one while the `PR title` check printed another bump. Mark a breaking change with `!` before the colon. `chore: BREAKING CHANGE: drop v1` is rejected. `chore!: drop v1` is accepted, and so is `fix: x BREAKING CHANGE: y`.
- The title must not contain a GitHub skip directive, in any letter case: `[skip ci]`, `[ci skip]`, `[no ci]`, `[skip actions]` or `[actions skip]`. The title is the squash commit subject, and GitHub starts no `push` workflow for a commit whose message holds one, so the `release` workflow would not run for the merge and nothing would say so. The title must not contain an em dash either, because the generated `CHANGELOG.md` copies the title and this repository allows none. `fix: skip ci` and `fix: [skip] x` are accepted.

### Type to bump

The `PR title` check prints the bump below for a valid title. The `release` workflow reads the same bump from the squash commit subject (see [The release](#the-release)), so the table also shows the version it produces.

| Title type | Bump | Next version from 0.6.0 | Next version from 1.4.2 |
|---|---|---|---|
| `feat` | minor | 0.7.0 | 1.5.0 |
| `fix`, `perf`, `revert` | patch | 0.6.1 | 1.4.3 |
| any type with `!` | breaking (MAJOR) | **1.0.0** | 2.0.0 |
| `build`, `chore`, `ci`, `docs`, `refactor`, `style`, `test` | none | no release | no release |
| several merges since the last tag | the highest bump among them | `fix` plus `feat` gives 0.7.0 | 1.5.0 |

`pyproject.toml` is authoritative for the type list: `allowed_tags`, `minor_tags` and `patch_tags` under `[tool.semantic_release.commit_parser_options]`. This page shows the list once, in the table.

> **Warning: a `!` title selects the next MAJOR version.** A breaking change bumps MAJOR even while the major version is 0, so the first merge whose title carries `!` releases 1.0.0 from any 0.x version. `feat` and `fix` titles stay on 0.x. Put `!` in an epic's title only when that epic is meant to release 1.0.0. The `PR title` check prints `bump: breaking` for such a title, so you see it before you merge.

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

## The release

The `release` workflow (`release.yml`) runs on every push to `main`. It releases what that push brought, or says that there is nothing to release. It runs in the `main-writer` concurrency group and in environment `release`, and it acts with a token from the release App. A pull request never changes a version, a tag or a release: they all come from this workflow.

A run does this, in order:

1. It mints the App token, narrowed to contents write, and checks out the tip of `main` with its whole history. It releases the tip, not the commit that started the run, so a re-run sees the real state of the remote and an older run never releases commits that a newer run already tagged. The checkout keeps its default credential persistence (`persist-credentials` is not set to `false`), because the push in step 6 authenticates with the token that the checkout leaves in the git configuration.
2. It sets the git identity to the App's bot user, `<slug>[bot]` with the address `<id>+<slug>[bot]@users.noreply.github.com`, and exports the same name and address as the commit author. Before it writes either, it checks that the slug is a valid GitHub login and that the id GitHub returns is a number, and it stops the run if not.
3. It records the commit `main` is at: the starting commit.
4. It runs python-semantic-release (PSR) through `make release-version`. PSR finds the newest tag that matches `{version}` and is reachable from `HEAD` and parses the commits after it. If one of them is releasable, PSR computes the next version, writes the files listed under [Tracked files](#tracked-files), commits `chore(release): X.Y.Z` and creates the annotated tag `X.Y.Z` (no `v`), all in the runner's clone only. It neither pushes nor creates a GitHub release. PSR only releases from a branch named `main`: on any other branch it prints `no release will be made` and changes nothing, so run it from `main`.
5. It runs `python3 tools/release_ops.py publish`, which checks the result before it writes anything. Exactly one commit sits on top of the starting commit (E-PUB-01), its subject is `chore(release): X.Y.Z` (E-PUB-02), the tag `X.Y.Z` points at it (E-PUB-03), it changes only the content of tracked files (E-PUB-04), and `uv.lock` changes by one line, the version of the `devbench` package (E-PUB-05).
6. It pushes the branch and the tag in one `git push --atomic`. If the remote refuses either, neither ref changes (E-PUB-06).
7. It makes sure the newest version tag has a GitHub release, with notes that GitHub generates from the pull request titles since the next older version tag, marked as the latest release.
8. It writes the `Release` job summary: the starting commit, the result, the tag, the GitHub release and the number of W-PUB-01 warnings.

A merge with nothing releasable (every commit since the newest tag is of type `build`, `chore`, `ci`, `docs`, `refactor`, `style` or `test`) ends green. PSR prints `No release will be made`, nothing is pushed, and `publish` prints `No release: no releasable commits since <tag>` (state S1 below).

The pinned PSR does its work in this order: it writes the changelog, then the `version_toml` files, then the `version_variables` files, then it runs the `build_command` (`uv lock --upgrade-package "$PACKAGE_NAME"`, then `git add uv.lock`), then it stages what it wrote and makes the commit, then it creates the tag. The `uv lock` step runs after `pyproject.toml` has its new version, which is what changes the lock.

### Dry runs

Two commands run the same steps and change nothing, and a third is the real run:

- `make release-dry-run` runs PSR with `--noop` in your clone. It prints the next version or `No release will be made`, and it leaves `git status --porcelain` empty and creates no tag. Run it from a clean checkout of `main`. It skips the `build_command`, so it cannot tell you that `uv.lock` is stale.
- `gh workflow run release.yml` dispatches the workflow from `main`. The `dry_run` input defaults to `true`, so a dispatch with no inputs is a dry run: PSR runs with `--noop`, `publish` runs with `--dry-run`, nothing is pushed, nothing is created, and the summary says `dry run`.
- `gh workflow run release.yml -f dry_run=false` is a real run. Use it after a break-glass merge, or to create a GitHub release that is missing (state S3).

A push to `main` is always a real run: only a dispatch can be a dry run.

### Tracked files

A release commit may change only the content of these files. `publish` reads the list from `[tool.semantic_release]` in `pyproject.toml` and refuses any other file, and any change to a listed file other than an edit of its content: a new or deleted file, a changed mode, a symlink or a submodule entry (E-PUB-04):

- `pyproject.toml`: the `project.version` field, from `version_toml`.
- `uv.lock`: the version of the `devbench` package, which PSR's `build_command` refreshes. The release commit must change this file by exactly one line (E-PUB-05).
- `CHANGELOG.md`: the new section, from the changelog file of `[tool.semantic_release.changelog.default_templates]`.
- `plugin/.claude-plugin/marketplace.json` and `plugin-authoring/.claude-plugin/marketplace.json`: the two `version` fields of each file, one under `metadata` and one in the plugin entry, from `version_variables`.
- `plugin/devbench-orchestrate/.claude-plugin/plugin.json` and `plugin-authoring/devbench-authoring/.claude-plugin/plugin.json`: the `version` field of each file, from `version_variables`.

The two plugins version in lockstep with devbench: after every release all six plugin `version` fields equal the release version, and a contract test checks that on every commit. Lockstep is how a plugin change reaches users. Claude Code keeps a user who added a marketplace from GitHub pinned to the `version` in a plugin's manifest until that value changes, so a plugin change that does not release leaves them on the old content. A plugin change therefore ships like any other change: through a pull request typed `fix` or `feat`, and the next release moves the six fields. The marketplace `owner` is not release metadata and no release touches it. PSR rewrites every `version` key followed by a semver in these four files, so keep a number that follows the word `version` out of their descriptions; a contract test fails if one appears.

Do not edit `CHANGELOG.md` or any version field by hand, in any pull request. The release workflow writes the entries above the `<!-- version list -->` marker and the version in every file listed above. The entries from `## [0.6.0] -- 2026-08-20` down were written by hand and stay as they are: a contract test compares them byte for byte.

A stale `uv.lock` on `main` makes `uv lock` rewrite more than one line, so E-PUB-05 refuses the push. A lock written by an older uv carries an older `revision` line, and the first `uv lock --upgrade-package` with the pinned uv rewrites it, which is a second changed line. Fix it with a pull request typed `build: refresh uv.lock` whose only change is the output of `uv lock --upgrade-package devbench`; never relax the guard. `publish` counts the changed lines of `uv.lock` itself, from its two versions, because `git diff --numstat` prints `-` for a file with a `-diff` or `binary` attribute; such an attribute on the lock does not change the answer.

### What the changelog looks like

PSR inserts each release directly below the `<!-- version list -->` marker, using its built-in Markdown template, and leaves the rest of the file alone. The heading is `## v<version> (<date>)`: the template writes the `v` itself, although the tag has none. Groups follow, one per commit type, each line a commit with its link. This section is an excerpt of what PSR wrote in a throwaway probe (the probe added one `fix: probe` commit to the commits since `0.6.0`; the groups `Bug Fixes` and `Build System` of the probe are left out):

```markdown
## v0.6.1 (2026-12-21)

### Chores

- **infra**: Remove EC2 remote dev box support
  ([#10](https://github.com/matthew-dresden/devbench/pull/10),
  [`30fb0e9`](https://github.com/matthew-dresden/devbench/commit/30fb0e9675d34dd787fea482078c6769293a3b40))

### Continuous Integration

- **release**: Merge into main only through the release App gate
  ([#18](https://github.com/matthew-dresden/devbench/pull/18),
  [`6f31fcc`](https://github.com/matthew-dresden/devbench/commit/6f31fcc5f28e3d0ebd42ff62f36dc1a80e7b7a75))
```

The first release lists every commit that is not excluded since `0.6.0`, not only the releasable one. `chore(release): X.Y.Z` commits are excluded by `exclude_commit_patterns`, so a later section never lists the previous release commit.

### What the PSR log says

`make release-dry-run` and `make release-version` run PSR with `-v`. PSR prefixes each line with the time and appends the file and line of its own source; the excerpts below leave those out. Two lines are only wording to read around: PSR prints a rocket after `The next version is:`, and `[NOP]` lines carry a shield in front. When nothing is releasable (a dry run on the commit `main` is at):

```text
INFO     Loading configuration from pyproject.toml
INFO     Using group 'main' options, as 'main' matches 'main'
WARNING  Token value is missing!
INFO     found 6 previous tags
INFO     The last full version in this branch's history was 0.6.0
INFO     The latest release in this branch's history was 0.6.0
INFO     Found 5 commits since the last release!
INFO     The type of the next release release is: no_release
INFO     No release will be made
0.6.0
No release will be made, 0.6.0 has already been released!
```

When a `fix` commit made a release possible, the dry run (`--noop`) names the version and lists what it would have done, and writes nothing:

```text
INFO     The type of the next release release is: patch
0.6.1
The next version is: 0.6.1!
[NOP] would have written your changelog to CHANGELOG.md
[NOP] would have updated versions in the following paths:
    pyproject.toml
    plugin/.claude-plugin/marketplace.json
    plugin/devbench-orchestrate/.claude-plugin/plugin.json
    plugin-authoring/.claude-plugin/marketplace.json
    plugin-authoring/devbench-authoring/.claude-plugin/plugin.json
[NOP] would have run the build_command uv lock --upgrade-package "$PACKAGE_NAME"
git add uv.lock
```

The same commits with `make release-version` end like this, and leave the commit `chore(release): 0.6.1` and the annotated tag `0.6.1` on it. The commit touches exactly the seven files of [Tracked files](#tracked-files): `CHANGELOG.md`, `pyproject.toml`, `uv.lock` and the four plugin manifests `plugin/.claude-plugin/marketplace.json`, `plugin/devbench-orchestrate/.claude-plugin/plugin.json`, `plugin-authoring/.claude-plugin/marketplace.json` and `plugin-authoring/devbench-authoring/.claude-plugin/plugin.json`:

```text
INFO     The type of the next release release is: patch
0.6.1
The next version is: 0.6.1!
INFO     found 'project.version' in source file contents, replacing with 0.6.1
INFO     Running build command uv lock --upgrade-package "$PACKAGE_NAME"
         git add uv.lock
WARNING  failed to detect shell, using default shell: /bin/zsh
Resolved 75 packages in 9ms
Updated devbench v0.6.0 -> v0.6.1
Build completed successfully!
```

The `found 'project.version'` line is the only version line in that log: PSR writes the four plugin manifests without logging a line for them, so read their new versions in the diff of the release commit.

PSR prints two `WARNING` lines on every run and neither is a failure. `Token value is missing!` is expected: there is no token in the environment of the PSR step. That does not make the step unable to write to GitHub, because the checkout in step 1 leaves the App token in the git configuration, a persisted credential that every program the step runs can read. The controls are the exact PSR pin, the `--exclude-newer` date cut-off on the `uvx` install and the guards E-PUB-01 to E-PUB-05, which run before any push. `failed to detect shell, using default shell` comes from the `build_command`, and its shell name depends on the machine. Never treat a clean log as the pass condition.

A breaking change (a `!` before the colon) makes PSR plan a MAJOR release even on 0.x: with `feat!: probe` on top of `0.6.0` the dry run printed `The type of the next release release is: major` and `1.0.0`, and with `feat: probe` it printed `minor` and `0.7.0`.

### States and recovery

Every failure maps to one of these states, and a re-run repairs each one.

| State at run start | PSR | `publish` | Result | Recovery |
|---|---|---|---|---|
| S0: releasable commits after the newest tag | commits and tags locally | guards, pushes atomically, creates the release | green, `Released X` | none needed |
| S1: only non-releasable commits | `No release will be made` | pushes nothing; the release exists, or I-PUB-05 | green, `No release` | none needed |
| S2: `HEAD` is the tagged release commit | nothing to do | the release exists | green | none needed |
| S3: the tag exists and its GitHub release is missing (an earlier run failed after the push) | nothing to do | creates the release | green, `Created missing GitHub release X` | dispatch `gh workflow run release.yml -f dry_run=false`. A re-run or a later merge that releases nothing also works. A later merge that does release does not, because only the newest tag gets its release, so the older release stays missing |
| S4: an earlier atomic push failed | recomputes the same version | pushes | green | re-run |
| S5: a guard fails (E-PUB-01 to E-PUB-05) | made the local commit and tag | refuses, pushes nothing | red | fix the cause on `main` through a pull request, for example refresh a stale `uv.lock`; the next run returns to S0 |
| S6: PSR or `uvx` fails (network, configuration) | error | not reached | red, nothing pushed | re-run; fix a configuration error through a pull request |
| S7: a commit that is not conventional landed by break-glass | ignores it | W-PUB-01 | green, with a warning | the next releasable merge releases it |
| Concurrency: a writer is already running | n/a | n/a | queued in `main-writer` | GitHub keeps one pending run per group, and any newer run replaces an older pending one, a dry-run dispatch included. A replaced `merge-to-main` dispatch must be dispatched again. A replaced pending `release` run, the one a push started, does not release its merge: the next push or a `-f dry_run=false` dispatch releases everything since the newest tag, so dispatch it when no other push is coming. Dispatch the next merge only after the previous release run ends, or the two merges are released as one version |

### Cautions

- The release push needs the App on the bypass list of every ruleset that guards what it writes: `main-protection`, `main-merge-gate` and `release-tags`. A ruleset that does not list it refuses the push, and `publish` reports E-PUB-06 with both refs unchanged. Add the App to `main-merge-gate` when step G-13 creates it.
- To create a missing release again for a test, delete the release with `gh release delete <tag> --yes` and omit `--cleanup-tag`: the `release-tags` ruleset forbids deleting the tag. Then dispatch with `-f dry_run=false`.
- GitHub's documentation does not describe the body of the `422` that `POST /releases` answers when the release already exists. `publish` treats a `422` whose error code is `already_exists` as I-PUB-04 and every other `422` as E-PUB-07; the `already_exists` code is observed in operation, not documented.
- A re-run executes the code on the tip of `main`, so a merge that landed between the first run and the re-run changes what the re-run releases. Dispatch nothing else until a recovery run ends.
- A merge whose subject holds a skip directive (see [Grammar](#grammar)) starts no `release` run. The gate and the `PR title` check refuse such a title, so this happens only through break-glass or a squash subject edited by hand. Run `gh workflow run release.yml -f dry_run=false`: it releases everything since the newest tag, that merge included.

## Break-glass

Use this only in an emergency, when the `merge-to-main` workflow cannot merge. Once the operator has applied step G-13, the `main-merge-gate` ruleset is what stops a person merging by hand, so the procedure turns it off for one merge:

1. Settings, Rules, `main-merge-gate`: set Enforcement to Disabled.
2. Merge with "Squash and merge". Set the commit title to exactly `<valid conventional title> (#<n>)` and clear the description box.
3. Set `main-merge-gate` back to Active at once.
4. The `release` workflow runs on the push of that merge as it does for any other, and reads the squash subject from `main`. A valid title releases as usual. A title that is not valid gives the warning W-PUB-01, and the next releasable merge releases the change (state S7 in [The release](#the-release)).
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

These steps put the checks in force. `PR A` is the pull request that introduced the checks on this page, `PR B` the pull request that added the merge gate (the `merge-to-main` workflow and `tools/release_ops.py merge`), `PR C` the pull request that added the release (the `release` workflow, `make release-version` and `tools/release_ops.py publish`), and `PR D` the pull request that added the plugin manifests to the tracked files and made the first release. Steps [G-18](secret-scanning.md#generic-pattern-scanning-g-18) and [G-19](secret-scanning.md#baseline-scan-g-19), which cover secret scanning, are in `secret-scanning.md`.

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
| G-14 | after G-13, and after any break-glass | on a scratch pull request that you accept merging if the rule is not in force: try "Squash and merge" on an open PR into `main`; run `gh pr merge <n> --squash` | UI "Merging is blocked" with "Cannot update this protected ref."; `gh pr merge` "the base branch policy prohibits the merge" (the CLI words it its own way; `gh api -X PUT repos/<owner>/<repo>/pulls/<n>/merge` returns HTTP 405 "Cannot update this protected ref.") |
| G-15 | after G-13 | compare the three rulesets (`main-protection`, `main-merge-gate`, `release-tags`) with [The release App and the rulesets](#the-release-app-and-the-rulesets) | only the documented differences (ids, timestamps) |
| G-16 | after PR C | `gh workflow run release.yml` (a dry run, because `dry_run` defaults to `true`) | green, with a `dry run` summary |
| G-17 | after PR C, before PR D | `gh release create 0.6.0 --verify-tag --title 0.6.0 --generate-notes --notes-start-tag 0.5.0` | `gh release view 0.6.0` works |
| G-20 | before PR A merges | on each machine that runs `make` or devbench in this repository: `uv --version`. If it is not `0.13.12`, install exactly that version (standalone installs: `uv self update 0.13.12`; otherwise the standalone installer for 0.13.12, first on `PATH`). On a Homebrew install already at 0.13.12, run `brew pin uv` so `brew upgrade` cannot move past the pin | `uv --version` prints `uv 0.13.12`; in a scratch clone of the PR A branch, `uv sync --locked` succeeds. If it fails, do not merge PR A until it passes |
| G-21 | whenever a PR changes the `Programming Language :: Python :: 3.N` classifiers, before dispatching its merge | add or remove the matching `Tests (Python X.Y)` contexts in `main-protection` (Settings, Rules), integration GitHub Actions | `gh api repos/matthew-dresden/devbench/rules/branches/main` lists exactly one `Tests (Python X.Y)` per declared version; the gate prints no W-GATE-01 |

## The release App and the rulesets

The merge gate and the release workflow act as one GitHub App, so that one identity can update `main`. These tables are the target state that steps G-4 to G-10, G-13 and G-15 reach.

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

If the key or the client id is missing, the token step fails, the run goes red and `main` is unchanged. If the App is missing from the `main-protection` bypass list, the merge is rejected (E-GATE-10). If the App is missing from the bypass list of `main-merge-gate` or `release-tags`, the release push is refused (E-PUB-06). If the required checks are removed from `main-protection`, the gate refuses (E-GATE-07).

## Troubleshooting by message id

Every refusal or failure of the merge gate has an id. Placeholders such as `<n>` stand for values the gate fills in. The exit code is the one `tools/release_ops.py merge` returns: 1 refused before any write, 3 configuration error, 4 GitHub rejected the merge or an API call failed, 5 merged but the commit subject is wrong. Two cases need care. A job summary that cannot be written exits 3 when everything else succeeded, and after a real merge the pull request is already merged, so do not dispatch again. A merge request that times out shows as `HTTP 0` with `request failed: <reason>` and exits 4, and the merge may or may not have happened, so check the pull request before you dispatch again. The messages of the release step have their own table, [Release messages](#release-messages).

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

### Release messages

Every refusal or failure of the release step has an id. Placeholders such as `<tag>` stand for values `publish` fills in. The exit code is the one `python3 tools/release_ops.py publish` returns: 0 done, 1 refused before any push, 2 usage error, 3 configuration error, 4 the push or GitHub failed. An `I-PUB` message goes to standard output with exit 0, and a `W-PUB` message is a warning that leaves the exit code alone. A refusal before the push leaves the remote as it was, so the run can be repeated once the cause is fixed. A job summary that cannot be written after a real push exits 3 although the release is done: the release is done, so do not run it again expecting another result. No line the tool prints or writes carries the token: it replaces the token, and the base64 form git sends it in, with `***`. Under GitHub Actions a refusal or a warning is also an `::error::` or `::warning::` annotation.

| ID | Message | Exit | Cause and fix |
|---|---|---|---|
| E-PUB-01 | `expected exactly one release commit on top of <sha7>, found <count>` | 1 | More than one commit sits after the starting commit: PSR made more than the one release commit, or something else added a commit during the run (state S5). Nothing was pushed. Read the PSR step log and run again. |
| E-PUB-02 | `release commit subject "<subject>" is not "chore(release): <X.Y.Z>"` | 1 | The one commit is not a release commit. Nothing was pushed. Check `commit_message` under `[tool.semantic_release]`. |
| E-PUB-03 | `tag <tag> does not point at the release commit <sha7>` | 1 | The tag is missing or sits on another commit. Nothing was pushed. Read the PSR step log. |
| E-PUB-04 | `release commit touches files outside the tracked set: <files>` | 1 | The release commit changed a file that [Tracked files](#tracked-files) does not list, or changed a listed file in some way other than its content; a submodule entry counts even when `.gitmodules` says to ignore it. `<files>` names the first kind as `<path>` and the second as `<path> (mode <old> to <new>)`, in git's modes (`100644` file, `100755` executable, `120000` symlink, `160000` submodule, `000000` no file). Nothing was pushed. Find what wrote the change, for example a `build_command` that does more than refresh `uv.lock`. |
| E-PUB-05 | `uv.lock changes more than the <package> version line; refresh uv.lock on main through a PR first` | 1 | `uv.lock` on `main` was stale or came from an older uv, so `uv lock` rewrote more than the version line. Nothing was pushed. Merge a `build: refresh uv.lock` pull request, then run again. |
| E-PUB-06 | `atomic push of <branch> and tag <tag> failed; neither ref changed: <git stderr>` | 4 | The remote refused the push, so neither ref moved. The usual cause is a ruleset that does not list the release App as a bypass actor (`main-protection`, `main-merge-gate` or `release-tags`), or a token that lacks contents write. Fix it and run again (state S4). |
| E-PUB-07 | `GitHub API error (HTTP <status>) on <METHOD> <path>: <message>` | 4 | A GitHub call failed. After a real push the tag exists, and the next run creates the missing release (state S3). The release lookup fails the same way in a re-run or a dry run, where nothing was pushed by that run. 401 and 403 point at the App token or its permissions, and 5xx at GitHub. `HTTP 0` means the request got no answer. |
| E-PUB-08 | `GH_TOKEN is not set` | 3 | The workflow takes the token from the App token step. When you run the tool by hand, export `GH_TOKEN` first. |
| E-PUB-09 | `config error: <table> is missing <key>`, `config error: <table> <key> must be <expected>`, or an `E-TITLE-2x` error from `load_rules` printed as it is | 3 | `pyproject.toml` lacks a key that the tracked-file list needs (`version_toml`, the changelog file, `project.name`), holds one of the wrong shape, or the title rules in it are malformed. Fix the file through a pull request. |
| E-PUB-10 | `--before <sha> is not HEAD or an ancestor of HEAD` | 1 | The starting commit that the workflow passed is not in the history of `HEAD`, so something rewrote the branch during the run. Nothing was pushed. Run again. |
| W-PUB-01 | `commit <sha7> on <branch> since <tag> is not a conventional commit: "<subject>"; it does not count toward any release` | unchanged | A commit landed on `main` without a valid title, for example by break-glass (state S7). The run goes on. The commit is not released, and the next releasable merge releases the rest. |
| I-PUB-01 | `released <tag>: pushed <branch> and tag <tag> atomically` | 0 | The release commit and its tag are on the remote. |
| I-PUB-02 | `No release: no releasable commits since <tag>` | 0 | Nothing since the newest tag is releasable. With `--dry-run` the line is `dry run: nothing to push; the planned version is in the PSR step log`. |
| I-PUB-03 | `created GitHub release <tag>` | 0 | The release was missing and now exists. With `--dry-run` the line is `dry run: would create GitHub release <tag>`. |
| I-PUB-04 | `GitHub release <tag> exists` | 0 | Nothing to create. A `422` answer to the create call that names the code `already_exists` is read the same way. |
| I-PUB-05 | `newest tag <tag> predates the release pipeline; nothing to reconcile` | 0 | The newest tag was made by hand (`0.6.0`), so there is no release to create for it. Step G-17 creates that one by hand. |

A git command that cannot run or that fails prints `git <command> failed: <reason>` and exits 3. It has no id.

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

### python-semantic-release

`PSR_VERSION` in the `Makefile` holds the python-semantic-release pin, and the `PSR` variable there is the one place that builds the command. Both `release-dry-run` and `release-version` run PSR through `uvx` with `--exclude-newer $(UVX_EXCLUDE_NEWER)`, the date that also freezes the linters. PSR is never a project dependency: no `pyproject.toml` dependency table and no `uv.lock` package names it, and a contract test checks that. A bump is one pull request typed `ci: ...` that changes the `PSR_VERSION` line. Run `make release-dry-run` before you open it, and compare the wording in [What the PSR log says](#what-the-psr-log-says) with what the new version prints.

### Linters

The `Makefile` is the single source for the actionlint pin (`ACTIONLINT_PY_VERSION`), the yamllint pin (`YAMLLINT_VERSION`) and the date that freezes their transitive dependencies (`UVX_EXCLUDE_NEWER`). This page names the variables and leaves the values to the `Makefile`. A bump is one pull request typed `ci: ...` that changes those lines.

### gitleaks

`GITLEAKS_VERSION`, `GITLEAKS_COMMIT` and the four release checksums `GITLEAKS_SHA256_*` in `src/devbench/constants.py` hold the gitleaks pin: six constants, bumped together. [secret-scanning.md](secret-scanning.md#pin-rule-and-bump-procedure) gives the pin rule and the bump procedure.
