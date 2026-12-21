# Secrets and secret scanning

Four layers are designed to keep secrets out of this repository and out of what devbench pushes. Three are in force today. This page names the layers and what each guarantees, shows you how to install the hooks, tells you what to do when a scan reports a finding, and states the rule that pins gitleaks.

## The four layers

| Layer | Scope | What it guarantees |
|---|---|---|
| devbench in-process scan of every push (pinned gitleaks). This layer does not exist yet. | everything devbench pushes, including checkpoint refs that never pass through hooks, once the layer exists | Once the planned devbench push scan (spec 2) lands: **the guarantee** for devbench's own pushes. A finding blocks the work unit and routes it to an automated fix. |
| `Secret scan (gitleaks)` CI job | every pull request to every base, and every push to `main` | A backstop. Required for `main`. A red job also stops devbench from merging a task pull request into an epic branch. |
| GitHub push protection and secret scanning | every push to GitHub, provider patterns | A backstop that does not depend on this repository's code. |
| gitleaks `pre-commit` and `pre-push` hooks | contributors who ran `make install-hooks` | Early warning on the contributor's machine. See the note below. |

The hooks are a contributor convenience, not the guarantee. They vary by machine and a contributor can skip them, so the CI job and GitHub push protection stay in force whether or not you install the hooks.

The first layer does not exist yet. Spec 2, the planned devbench push scan, adds it and adds its procedures to this page. Until it lands, devbench does not scan its own pushes, and only the three repository layers are in force. The rest of this page covers those three.

## Install the hooks

```bash
make install-hooks
```

The target registers a pre-commit hook and a pre-push hook with `pre-commit`. On first use, pre-commit builds the pinned gitleaks from the frozen commit named in `.pre-commit-config.yaml`, which needs network access.

- The pre-commit hook scans the staged changes and blocks the commit on a finding.
- The pre-push hook scans exactly the commits you push. For a branch with no remote ancestor, it scans from `origin/main`. If it cannot resolve the base ref, it prints `gitleaks-push: cannot resolve <ref>` and exits 1 instead of scanning nothing.
- Both hooks print redacted findings. The existing `pre-push-validate` hook still runs.

If pre-commit cannot build the hook (no network, a Go bootstrap failure), fix your environment. CI is unaffected.

## The CI job

`Secret scan (gitleaks)` runs on every pull request whatever its base branch, and on every push to `main`. It checks out the full history. For a pull request, the pinned gitleaks action lists the commits through the pull request commits API, without pagination, so it reads about 30 commits, and it scans them with first-parent, no-merge log options. The job does not scan commits beyond the 30th, or commits that reach the branch only through the second parent of a merge. Within the commits it does scan, it reads each commit rather than the final tree, so a secret that a pull request adds and later removes is still a finding. The other layers are the cover for the gap. Scanning the whole range directly is a later improvement. A fork pull request runs the job with the read-only token and needs no secret.

The job reads the gitleaks version from `make -s print-gitleaks-version`, so the workflow holds no version literal of its own. Pull request comments and artifact uploads are off. A finding never reaches a comment or a downloadable artifact on this public repository, and the job summary shows the redacted finding. A finding fails the job with gitleaks exit code 2.

## When a scan reports a finding

A hook that finds a secret refuses the commit or the push and prints the redacted finding. The CI job fails and shows the redacted finding in its summary. In both cases:

1. Remove the secret from the commits. For a hook finding, amend or rewrite the unpushed commits. For a CI finding, rewrite the branch history with a rebase and push again. A new commit that deletes the secret does not clear a CI finding, because the job reads each commit it scans, not the final tree.
2. If the secret is real, rotate it: revoke it at its issuer and issue a new one.
3. Keep unredacted gitleaks output out of issues, pull requests and chat.

A secret that reached the repository before the CI job existed sits in no pull request's range. The baseline scan under [Baseline scan (G-19)](#baseline-scan-g-19) finds it.

## False positives

When a finding is a false positive, add its fingerprint to `.gitleaksignore` at the repository root, in a pull request that a reviewer approves. gitleaks prints a `Fingerprint:` line with each finding. The file holds one fingerprint per line, and lines that start with `#` are comments, so state in a comment why each entry is a false positive. A pull request that only edits `.gitleaksignore` takes the type `chore:`.

Never disable the CI job or make it optional. The repository has no gitleaks configuration file, so the built-in rules apply.

## Pin rule and bump procedure

`GITLEAKS_VERSION` and `GITLEAKS_COMMIT` in `src/devbench/constants.py` are the single source of the gitleaks pin.

- The `Makefile` reads `GITLEAKS_VERSION` through `tools/read_constant.py` (`make print-gitleaks-version`), and the CI job reads it through `make`.
- The hook `rev` in `.pre-commit-config.yaml` and its `# frozen: v<version>` comment must equal the two constants, because pre-commit cannot read variables. A contract test fails the pull request when they drift.

A bump is one pull request, typed `build: bump gitleaks to <v>`, that changes `GITLEAKS_VERSION`, `GITLEAKS_COMMIT` and the hook `rev` line together. Resolve the new release tag to its commit with this command, and use the `^{}` line when both lines print:

```bash
git ls-remote https://github.com/gitleaks/gitleaks 'refs/tags/v<v>' 'refs/tags/v<v>^{}'
```

Then run `make validate`. It fails when the three values disagree.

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

This section holds the live results of the two steps above. It stays a placeholder until the operator runs them.

- G-18, the API response and the resulting status: to be recorded after go-live.
- G-19, the baseline result (the exit code and the number of triaged findings, never the findings): to be recorded after go-live.
