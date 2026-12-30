# Secrets and secret scanning

Four layers keep secrets out of this repository and out of what devbench pushes. This page names the layers and what each guarantees, describes the runtime layer, shows you how to install the hooks, tells you what to do when a scan reports a finding, and states the rule that pins gitleaks.

## The four layers

| Layer | Scope | What it guarantees |
|---|---|---|
| devbench in-process scan of every push (pinned gitleaks), repeated by the push broker in its staging repository | everything devbench pushes, including checkpoint refs that never pass through hooks | **The guarantee** for devbench's own pushes is the push broker's scan in its staging repository, the last step before the upload ([who can push](git-ops-modes.md#who-can-push)); the scan that `git-ops` and `git-ops-finalize` run first is early feedback ([how it works](git-ops-modes.md#secret-scan-before-every-push)). Both fail closed: a finding, a missing or wrong scanner, or any fail-open sign stops the push. A finding in the staged changes or an unpushed commit goes to the executor to fix ([the fix loop](git-ops-modes.md#when-a-secret-is-found)) and blocks the work unit only when its budget is spent; every other refusal blocks the work unit. |
| `Secret scan (gitleaks)` CI job | every pull request to every base, and every push to `main` | A backstop. The `Secret scan (gitleaks)` check becomes required for `main` once the ruleset change G-2 ([releasing.md](releasing.md#operator-steps)) is applied. A red job also stops devbench from merging a task pull request into an epic branch. |
| GitHub push protection and secret scanning | every push to GitHub, provider patterns | A backstop that does not depend on this repository's code. |
| gitleaks `pre-commit` and `pre-push` hooks | contributors who ran `make install-hooks` | Early warning on the contributor's machine, not the guarantee ([why](#install-the-hooks)). |

**Before an agent starts.** `check` and `start` also scan what an agent session can read for a GitHub token and refuse to run on a finding. [Who can push](git-ops-modes.md#who-can-push) says what is scanned and how to clear a finding.

## The runtime layer

devbench scans what it pushes with the pinned gitleaks before the upload, twice. `git-ops` and `git-ops-finalize` scan in process, which is early feedback: in `git-ops` it is what sends a finding to the executor to fix, while `git-ops-finalize` has no unit to send one to and records it for a human. The push broker that `devbench start` hosts then repeats the scan in its own staging repository with the gitleaks it verified at start, never the one on an agent's `PATH`, and pushes from there. That second scan is the guarantee: it is the last step before the upload, it runs on the broker's own scanner and repository, and the broker is the component that holds the GitHub token. [Who can push](git-ops-modes.md#who-can-push) says what holds and which limits remain. Together the scans cover every push `git-ops` and `git-ops-finalize` make, the commits the server lacks and their messages, an annotated tag's message and the message of every tag it points to (the broker scans these even when the tag points at a commit the server already holds), the rebased branch of a conflict retry, the staged changes before each commit (run in process by `git-ops` and `git-ops-finalize`; the broker does not repeat this one, it scans the commit that results), and the title and body of every pull request. The scanned range comes from the server's live `git ls-remote` advertisement, run by the push broker, never from local remote-tracking refs.

The scan fails closed. It refuses on a finding, a missing or other-version scanner, unusable operator rules, an unexpected exit code, an unreadable report, a commit count that does not match, a merge commit in the range, or a timeout. Findings carry rule, file, line and commit only. The repository's own `.gitleaks.toml`, `.gitleaksignore` and `gitleaks:allow` comments have no effect on it, and an operator extends the rules only through [`backlog/config/gitleaks.toml`](git-ops-modes.md#what-a-repository-cannot-change). [Secret scan before every push](git-ops-modes.md#secret-scan-before-every-push) has the full rules. Install the scanner with `make install-gitleaks`; `devbench check` and `devbench start` fail before they do any work when it is missing.

The rest of this page covers the hooks and the CI job.

## Install the hooks

```bash
make install-hooks
```

The hooks are a contributor convenience, not the guarantee. They vary by machine and a contributor can skip them, so the CI job and GitHub push protection stay in force whether or not you install them.

The target registers a pre-commit hook and a pre-push hook with `pre-commit`. On first use, pre-commit builds the pinned gitleaks from the frozen commit named in `.pre-commit-config.yaml`, which needs network access.

- The pre-commit hook scans the staged changes and blocks the commit on a finding.
- The pre-push hook scans exactly the commits you push. For a branch with no remote ancestor, it scans from `origin/main`. If it cannot resolve either end of the range, it prints `gitleaks-push: cannot resolve <ref>` and exits 1 instead of reporting a clean push.
- Both hooks print redacted findings. The existing `pre-push-validate` hook still runs.

If pre-commit cannot build the hook (no network, a Go bootstrap failure), fix your environment. CI is unaffected.

## The CI job

`Secret scan (gitleaks)` runs on every pull request whatever its base branch, and on every push to `main`. It checks out the full history, but for a pull request the pinned gitleaks action does not scan all of it. The action lists the pull request's commits through the pull request commits API without pagination, which returns at most 30, and it scans them with first-parent, no-merge log options. The job therefore scans at most the first 30 commits of a pull request, and it skips commits that reach the branch only through the second parent of a merge. A force-push changes what the next run scans, because the action lists the commits the pull request holds at that moment. The other layers cover the gap, and scanning the whole range directly is a later improvement. Within the commits it does scan, the job reads each commit rather than the final tree, so a secret that a pull request adds and later removes is still a finding. A fork pull request runs the job with the read-only token and needs no secret.

The job reads the gitleaks version from `make -s print-gitleaks-version`, so the workflow holds no version literal of its own. Pull request comments and artifact uploads are off, so a finding never reaches a comment or a downloadable artifact on this public repository. The action runs gitleaks with `--redact` and `--exit-code=2` (gitleaks exits 1 on a finding by default), so gitleaks exits 2 on a finding, and the action then fails the step. The redacted finding is in the job log. The job summary lists each finding's rule, a commit link, a "View Secret" link, the line, the author, the email, the date and the file. It shows no snippet.

## When a scan reports a finding

A hook that finds a secret refuses the commit or the push and prints the redacted finding. The CI job fails: its log holds the redacted finding, and its summary names the rule, the commit and the file. In both cases:

1. Remove the secret from the commits. For a hook finding, amend or rewrite the unpushed commits. For a CI finding, rewrite the branch history with a rebase and push again. A new commit that deletes the secret does not clear a CI finding, because the job reads each commit it scans, not the final tree.
2. If the secret is real, rotate it: revoke it at its issuer and issue a new one.
3. Keep unredacted gitleaks output out of issues, pull requests and chat.

A secret that reached the repository before the CI job existed sits in no pull request's range. The baseline scan under [Baseline scan (G-19)](#baseline-scan-g-19) finds it.

## False positives

When a finding is a false positive, add its fingerprint to `.gitleaksignore` at the repository root, in a pull request that a reviewer approves. That file silences the hooks and the CI job only: devbench's own push scan ignores it, so a false positive inside commits devbench is about to push is resolved by removing the text or by an allowlist in the operator-owned [`backlog/config/gitleaks.toml`](git-ops-modes.md#what-a-repository-cannot-change). gitleaks prints a `Fingerprint:` line with each finding. The file does not exist yet: the first false positive creates it. It holds one fingerprint per line, and lines that start with `#` are comments, so state in a comment why each entry is a false positive. A pull request that only edits `.gitleaksignore` takes the type `chore:`.

Never disable the CI job or make it optional. The repository has no gitleaks configuration file, so the built-in rules apply.

## Pin rule and bump procedure

`GITLEAKS_VERSION`, `GITLEAKS_COMMIT` and the four release-tarball checksums are the single source of the gitleaks pin, all in `src/devbench/constants.py`. No doc, skill, script or workflow holds a version or a checksum, so a bump changes one place.

- The `Makefile` reads `GITLEAKS_VERSION` through `tools/read_constant.py` (`make print-gitleaks-version`), and the CI job reads it through `make`.
- `make install-gitleaks` (`scripts/install-gitleaks.sh`) reads the version and the checksum for the host platform through the same tool, downloads the release tarball, refuses it unless its SHA-256 matches, and refuses the binary unless `gitleaks version` prints the pin. Every `Tests (Python X.Y)` leg in CI runs it.
- devbench's own scan imports `GITLEAKS_VERSION` and refuses any other scanner.
- The hook `rev` in `.pre-commit-config.yaml` and its `# frozen: v<version>` comment must equal the version and commit constants, because pre-commit cannot read variables. A contract test fails the pull request when they drift.

A bump is one pull request, typed `build: bump gitleaks to <v>`, that changes these together:

- `GITLEAKS_VERSION` and `GITLEAKS_COMMIT` in `src/devbench/constants.py`.
- `GITLEAKS_SHA256_LINUX_X64`, `GITLEAKS_SHA256_LINUX_ARM64`, `GITLEAKS_SHA256_DARWIN_X64` and `GITLEAKS_SHA256_DARWIN_ARM64` in the same file, copied from the release's `gitleaks_<v>_checksums.txt`.
- The hook `rev` line and its `# frozen: v<version>` comment in `.pre-commit-config.yaml`.

Then run `make install-gitleaks` on each machine that pushes. The reader tool's own test, `tests/unit/test_read_constant.py`, holds the version and the commit as test data and fails until they match; `grep -rn '<old version>' tests/` lists every place a test holds the old version. The version literals in `tests/unit/test_release_workflows.py` are stub inputs for the CI step scripts and need no change.

Resolve the new release tag to its commit with this command, and use the `^{}` line when both lines print:

```bash
git ls-remote https://github.com/gitleaks/gitleaks 'refs/tags/v<v>' 'refs/tags/v<v>^{}'
```

Then run `make validate`. It fails while any of these values disagree.

## Generic pattern scanning (G-18)

GitHub documents scanning for generic (non-provider) patterns only for organization-owned repositories with GitHub Secret Protection. A user-owned repository such as this one can expect a refusal or an unchanged `disabled` status. The operator asks once through the API, after the pull request that adds the `Secret scan (gitleaks)` job merges, together with the steps G-1 to G-3 in [releasing.md](releasing.md#operator-steps):

```bash
gh api -X PATCH repos/matthew-dresden/devbench -f 'security_and_analysis[secret_scanning_non_provider_patterns][status]=enabled'
gh api repos/matthew-dresden/devbench --jq .security_and_analysis.secret_scanning_non_provider_patterns.status
```

The second command prints `enabled` when GitHub accepts the request. If the first command returns an error, or the status stays `disabled`, record the response under [Recorded outcomes](#recorded-outcomes-g-18-and-g-19) in a `docs:` pull request and stop. Nothing else follows: the built-in gitleaks rules (private keys, generic API keys and similar) cover the same class of secret in the CI job.

## Baseline scan (G-19)

The operator runs this one-time scan after the pull request that adds the `Secret scan (gitleaks)` job merges.

1. Run `gitleaks version`. It prints the pinned version (the value `make -s print-gitleaks-version` prints). If it prints another version, install the pinned release.
2. In a clean clone of `main`, run:

   ```bash
   gitleaks git --redact --verbose .
   ```

Exit code 0 means the history holds no finding. Otherwise gitleaks prints a redacted list for the operator to triage: rotate every real secret, and add each confirmed false positive to `.gitleaksignore` in a `chore:` pull request. Never paste unredacted output anywhere.

## Recorded outcomes (G-18 and G-19)

This section holds the live results of the two steps above, run on 2026-12-21.

- G-18: the `PATCH` request returned HTTP 200 and `secret_scanning_non_provider_patterns.status` stayed `disabled`, so GitHub does not turn on generic pattern scanning for this user-owned repository, as the section above expected. The built-in gitleaks rules in the CI job cover the same class of secret.
- G-19: the pinned gitleaks (`gitleaks git --redact --verbose .` on `main`) exited 1 with 5 findings. All 5 were triaged as placeholder text, not credentials: 3 are a fake example value in a test file that no longer exists on `main`, and 2 are the example Slack webhook URL that `docs/slack-notifications.md` prints to show what a real URL looks like. Their fingerprints are in `.gitleaksignore`, each with a comment saying why it is a false positive.
