# Git-ops execution modes

DevBench's `cmd_git_ops` supports four mutually-exclusive execution
modes. Pick the mode that matches the operator's review posture and
PR-granularity needs.

For the orchestrator's interactive vs non-interactive run-time modes,
see [`docs/execution-modes.md`](execution-modes.md). This doc is
specifically about the per-task git workflow after reviews pass.

## At a glance

| Mode | YAML knobs | Per-task PR? | Auto-merge? | Use when... |
|------|------------|--------------|-------------|-------------|
| Multi-PR (default) | _none_ | Yes | Yes (on green CI) | You trust judges + CI to gate; no human review needed per PR. |
| Single-branch + defer-PR | `git_ops.single_branch: <branch>` + `git_ops.defer_pr: true` | No (one batch PR; the branch is pushed after each commit) | No by default; opt-in via `git_ops.auto_merge: true` (requires `auto_finalize: true`; CI watcher must report GREEN before merge fires) | You want one PR for the whole batch (e.g., dependent tasks must land atomically). |
| Pause-before-merge (#101) | `git_ops.pause_before_merge: true` | Yes | No -- waits for human merge | You want per-task granularity AND per-PR human gating without blocking the orchestrator. |
| Local-only | `git_ops.single_branch: <branch>` + `git_ops.defer_pr: true` + `git_ops.local_only: true` | No (no PR ever) | N/A (no remote) | Operational workflows -- AWS teardowns, evidence capture, scheduled audits -- where devbench drives work but the target "repo" has no GitHub remote and never pushes. See [`operational-work.md`](operational-work.md). |

The schema rejects the illegal combinations at config load:

- `pause_before_merge: true` + `defer_pr: true` -- mutually exclusive.
- `pause_before_merge: true` + `single_branch: <name>` -- mutually
  exclusive (single-branch has no per-unit branch to PR from).
- `local_only: true` without `defer_pr: true` -- a local-only repo has
  no remote to push to; PR creation is meaningless.
- `local_only: true` + `pause_before_merge: true` -- there is no PR to
  pause before merging.
- `local_only: true` + any `repos:` entry without an explicit
  `default_branch:` -- there is no `origin/HEAD` to fall back to.
- `local_only: true` + an explicit `git_ops.push_after_commit: true` or `git_ops.push_checkpoints: true` -- a local-only
  repo has no remote to push to or mirror to; each key resolves to `false` under `local_only`, and only an explicit
  `true` is rejected.
- `isolate_worktrees: true` + `single_branch: <name>` -- mutually
  exclusive. git allows a branch to be checked out in exactly one worktree at
  a time, while single-branch mode exists to land every unit on one shared
  branch, so the two models cannot both hold.

## Checkout isolation and interrupted work

By default every work unit runs in one shared checkout. That is what makes an
interruption expensive: a unit stopped mid-flight leaves uncommitted work in
the tree, so the next unit to claim has to displace it before it can safely
commit under its own message.

devbench handles that displacement in three layers, in order:

1. **Checkpoint.** Before work becomes unreachable -- at the stop handler,
   before any quarantine, after each `log-tdd` phase entry and when a quota
   wait begins -- the checkout is snapshotted to a
   `refs/devbench/checkpoint/<unit-id>` ref. A ref keeps its commit reachable,
   so unlike a stash entry it survives `git stash clear` and garbage
   collection. Inspect one with `git show refs/devbench/checkpoint/<unit-id>`.
   With `git_ops.push_checkpoints` on (the default) the ref is also mirrored to `origin`, so the work can be recovered
   in a fresh clone; see [Checkpoint refs on origin](#checkpoint-refs-on-origin).
2. **Quarantine.** Foreign paths are stashed per owning unit under a
   `devbench-quarantine:<owner-id>` message, clearing the tree for the
   claiming unit.
3. **Restore.** When a displaced unit is itself the one claiming, its entry is
   returned to the tree before the claim proceeds, so it resumes on the
   attempt it already produced instead of re-executing its Changes Manifest
   from scratch. The restore is bounded by that unit's own Manifest and
   refuses to overwrite a newer attempt; either refusal leaves the entry
   intact and fails the claim rather than discarding work.

`isolate_worktrees: true` removes the problem instead of managing it: each
unit claims into its own git worktree under `.devbench-worktrees/<repo>/`,
backed by the same object store, so two units never share a working tree and
nothing has to be displaced. It requires per-unit branches, which is why it
cannot combine with `single_branch`. Single-branch workspaces rely on the
three layers above.

## Checkpoint refs on origin

Work that is not committed yet lives only in the working tree. devbench protects it by writing a snapshot of the
checkout to a `refs/devbench/checkpoint/<unit-id>` ref and, with `git_ops.push_checkpoints` on (the default), mirroring
that ref to the same name on `origin`, so the work survives the loss of the machine. `local_only: true` turns the mirror
off, and so does `push_checkpoints: false`; the local ref is written either way.

**When a snapshot is taken.** When `devbench stop` interrupts a unit (the snapshot comes first, the unit goes back to
`in-queue`, and the mirror comes last); when `devbench claim` is about to quarantine another unit's uncommitted work out
of the checkout; and when `devbench set-status <id> blocked` quarantines a unit's residue. The block-time snapshot needs
the unit file to name its checkout with a `- **Local path:**` line; a unit file without that line is neither quarantined
nor checkpointed at block time. It also needs a `- **Repo:**` line that names a configured repository: without one the
residue is quarantined but not snapshotted. Each unit that owns a displaced path gets its own ref; residue that no unit
declares is stashed without a snapshot, unless it sits in the same tree as a unit's work, which the snapshot holds
whole. A clean tree writes no ref. The same snapshot is also taken after each `log-tdd` entry for the phases `RED`,
`GREEN` and `REFACTOR`, and when a quota wait begins (see **At each TDD phase and quota wait** below); no timer takes
one. After a hard crash (a SIGKILL, for example) the ref of the newest snapshot that succeeded still holds the work as
of that moment; anything written after it is not in a ref.

**At each TDD phase and quota wait.** After `devbench log-tdd` writes a `RED`, `GREEN` or `REFACTOR` entry for an
in-progress unit, and when a quota wait begins, devbench takes the snapshot of that unit and, with
`git_ops.push_checkpoints` on, mirrors it. `log-tdd` prints its JSON line before it does this and exits as it always
did: a snapshot or mirror that fails or is refused is only logged (`[CHECKPOINT_SKIPPED]`, `[CHECKPOINT_MIRROR_FAILED]`
or `[CHECKPOINT_MIRROR_REFUSED]`), and a quota wait goes on with the unit's status unchanged. The orchestrator-written
phases (`RED_OBSERVED` and `GREEN_GREEN_OBSERVED`) take no snapshot, and neither does a unit that is not in progress or
has no checkout. A quota wait snapshots the first in-progress unit only, which with several sessions in one workspace
may belong to another session, and a run that ends without waiting (`on_exhaustion: fail` or `on_exhaustion: drain`)
takes none, and a wait that times out takes no second one (see
[Quota wait-and-resume](quota-handling.md#work-checkpoint-at-the-start-of-a-wait)). The local ref is written whatever
`git_ops.push_checkpoints` says, so every phase entry that finds changed work adds objects to the clone, and each entry
waits for the snapshot and the mirror within the limits under **Mirroring** and **When a snapshot is skipped**. A tree
that still has changes is snapshotted and mirrored at every entry, even if nothing changed since the last one, and
devbench does not skip, throttle or cap them. A refusal that repeats the owning unit's newest one (the same rules, files
and lines) writes no new findings file and no new `[SECRET_SCAN_PENDING]` comment, though the log line and the Slack
warning (at most one per 30 minutes) still go out; the executor reads that comment at the start of its next run, not
while it is working. Only the unit's newest findings file is compared, so findings that change at every entry (two
secrets that alternate, or a line that moves) write a new file and a new comment each time.

**What a snapshot holds.** The whole working tree: tracked changes, staged files, and untracked files that
`.gitignore`, `.git/info/exclude` and your global ignore file do not exclude. An untracked ignored file, such as `.env`,
is never in it; a file you staged with `git add -f`, or one that is tracked, is in it whatever the ignore rules say. The
snapshot is one commit whose parent is the commit the checkout was on, built through a temporary index, so your index,
working tree and stash list are untouched. One snapshot covers the whole checkout: when several units are displaced at
once each gets its own ref and every ref points at the same commit, so recovering one unit's ref restores the other
units' files too.

**Mirroring.** A mirror goes through the push broker and the same secret scan as every other push, and uploads only
`refs/devbench/checkpoint/*`: never a branch, a tag, or a forced update of anything else. The broker call is abandoned
after 20 seconds. Taking the snapshot is not part of that bound, and a stop has shutdown work of its own (closing the
Docker proxy, for one, is bounded separately), so a stop can take longer than the 30-second wait of
`devbench stop-instance`; by then the local ref is written and the unit is already `in-queue`. A mirror that succeeds
logs `[CHECKPOINT_MIRRORED]` with the unit ids.

**When a mirror fails.** No network, no token, no `origin`, a rejected push, the 20-second limit, or a broker that cannot
be reached: devbench logs `[CHECKPOINT_MIRROR_FAILED]` with the unit ids and git's reason (never the token), keeps the
local ref, sends one Slack warning per 30 minutes when Slack notifications are configured (see
[Durability warnings](slack-notifications.md#durability-warnings)), and carries on: a failed mirror never fails a stop,
a claim or a block. The next snapshot tries again. This is the second place where a command that cannot reach the broker
does not exit 1; the first is [Branch pushes in deferred mode](#branch-pushes-in-deferred-mode). A request the broker
itself refuses (`[BROKER_REFUSED]`) is also a warning here, unlike the branch push, where it exits 1. If the scan itself
runs past the 20 seconds, a secret it finds afterwards is not reported to the unit: that mirror is logged as failed with
the time limit as its reason, nothing is pushed, and the next snapshot tries again. A failed delete of a finished unit's
ref is also logged and never fails the command, but nothing retries it by itself (see
[Checkpoint ref lifecycle](#checkpoint-ref-lifecycle)).

**When a mirror is refused.** If the secret scan finds a secret in the snapshot or in an unpushed commit below it, or the
scanner is missing or cannot be trusted, nothing is pushed and devbench logs `[CHECKPOINT_MIRROR_REFUSED]`. For a finding
it writes `.devbench/secret-findings/<unit-id>-checkpoint-<k>.json` (rule, file, line and commit, never the value) and
appends a `[SECRET_SCAN_PENDING]` comment to each unit that owns an affected file; the executor reads it at the start of
its next run. A finding in a file no unit declares, and a finding in a commit message, go to every unit the snapshot
covers. Every later mirror refuses the same secret until it is removed. A merge commit among the unpushed commits is
refused as well, with the scanner's reason.

**When a snapshot is skipped.** A repository with no commit yet, no git identity, a git failure, or a git command that
runs longer than 60 seconds gives `[CHECKPOINT_SKIPPED]`, and the stop, the claim, the block, the `log-tdd` entry or the
quota wait goes on. A very large untracked tree can reach that limit, and files that a git filter rewrites (for example
Git LFS) are not guaranteed to restore as they were.

Refs written by an earlier release (stash-shaped, local only) are never pushed retroactively; only a snapshot written
after the upgrade is mirrored.

### Exposure

A snapshot holds the whole working tree, including untracked files that `.gitignore` does not exclude, and its parent is
the commit the checkout was on, so every unpushed commit below it is uploaded with it. On a public repository anyone can
read the ref and those commits. Deleting a ref from `origin` removes the name, not what a clone or a fork already
fetched: deletion is not erasure. An untracked ignored file is never uploaded; a file you staged with `git add -f`, or
that is tracked, is uploaded with the snapshot whatever the ignore rules say. To keep in-progress work off `origin`, set
`git_ops.push_checkpoints: false`; because unpushed work also reaches `origin` through the branch, set
`git_ops.push_after_commit: false` as well and do not run `git-ops-finalize`. Turning the key off does not remove refs
that are already on `origin`. The manual cleanup is in [Checkpoint ref lifecycle](#checkpoint-ref-lifecycle).

### Recovering work in a fresh clone

If the machine that held an unfinished unit is gone, the checkpoint on `origin` holds the work. Run these lines,
replacing the placeholders (`<origin-url>` is the repository's URL, `<dir>` a new directory, `<branch>` the name for the
recovered branch, `<unit-id>` the unit as it appears in the ref name):

<!-- checkpoint-recovery-procedure -->
```bash
git clone <origin-url> <dir>
git -C <dir> fetch origin '+refs/devbench/checkpoint/*:refs/devbench/checkpoint/*'
git -C <dir> switch -c <branch> refs/devbench/checkpoint/<unit-id>~1
git -C <dir> restore --source=refs/devbench/checkpoint/<unit-id> --worktree -- .
git -C <dir> status --short
```

`git clone` does not fetch `refs/devbench/*`, so the second line asks for them. `<unit-id>~1` is the commit the unit was
on, so the branch is rebuilt even if it was never pushed. The restore writes the snapshot into the working tree,
including files that were not in that commit; they come back unstaged, and `git-ops` stages by Manifest. Then restart
devbench; if the backlog copy shows the unit `in-progress`, run `devbench set-status <id> in-queue` first. Losing the
workspace itself (`backlog/`) is out of scope.

| Symptom | Meaning | Operator action |
|---|---|---|
| `git ls-remote origin 'refs/devbench/checkpoint/<unit-id>'` prints nothing | no snapshot reached `origin` (clean tree, mirror failed, toggle off, or deleted at a terminal state) | recover from the unit's branch on `origin` if it was pushed; otherwise the uncommitted work is lost |
| `switch` fails with "invalid reference" | the fetch did not bring the ref | rerun the fetch line; check the unit ID's case |
| `switch` fails because `<branch>` exists | the branch already exists in this clone | `git -C <dir> switch <branch>`, then run the restore line |
| The ref was written by an earlier release (stash-shaped) | its first parent is still `HEAD` and its tree is the tracked worktree | the same procedure works; untracked files were never captured |

### Checkpoint ref lifecycle

The table follows a checkpoint ref from its writing to its deletion. The first two rows are described in the sections above.

| Stage | What happens |
|---|---|
| Written | devbench saves a unit's unfinished work as the local ref `refs/devbench/checkpoint/<unit id>` in the clone, at the moments listed above. |
| Mirrored | With `git_ops.push_checkpoints` on, the same ref is copied to `origin` through the push broker. |
| Deleted | With the key on, when a Task that has a local checkpoint ref becomes `done` or `declined`, or is removed with `devbench remove`, the ref is deleted from `origin`. |
| Kept | The ref stays on `origin` when the delete fails, when the key is off at that moment, or when the unit has no local checkpoint ref. |
| Local ref | devbench never deletes the local ref. It stays in the clone after the ref on `origin` is gone. |

The delete is one `git push origin --delete refs/devbench/checkpoint/<unit id>` made through the push broker, so the token
stays with the broker like every other push. It uploads nothing, so no secret scan runs, and it removes only that ref: no
branch and no other ref is touched. It runs once the change is written and, for a command that appends a comment, once
the comment is appended, never while the backlog lock is held, and it gives up after 20 seconds. A ref that is already
absent counts as deleted.

These commands delete the ref of a Task that has a local checkpoint ref: `mark-done`, `check-merge` (when it finds the
pull request merged), `decline`, `set-status` to `done` or `declined` (one unit, or the bulk form with `--include` and
`--exclude`), and `remove`. `remove` deletes the ref whatever the unit's status, so removing an in-progress Task leaves
the local ref as the only copy of its saved work. A bulk `set-status` deletes after the whole batch is written, one unit
after the other. Moving a unit to any other status never deletes its ref, and none of these commands deletes anything
for a unit that is not a Task.

#### When a delete fails

A delete that cannot finish (the broker is not running or refuses the request, `origin` is unreachable, the push is
rejected, or the 20 seconds pass) never stops the command. The status change stays written, the command prints what it
printed before and exits as before, and a warning is logged:
`[CHECKPOINT_REMOTE_DELETE_FAILED] <unit id>: <reason>. Remove it with: git push origin --delete refs/devbench/checkpoint/<unit id>`.
A success is logged as `[CHECKPOINT_REMOTE_DELETED] <unit id>`. Each unit of a bulk run gets its own delete and its own
20 seconds, so an unreachable `origin` can delay a bulk run by up to 20 seconds for every unit that has a local ref. If the
bulk write itself fails partway, no delete runs, and the refs of the units already written stay until you remove them
yourself.

#### Manual cleanup

A ref can stay on `origin` after a failed delete, after a period when `git_ops.push_checkpoints` was on and is now off
(turning the key off does not remove refs already on `origin`), or for a unit whose delete never ran. Run these in your own
shell, in a clone whose `origin` you can push to; devbench's broker is not involved (see [Who can push](#who-can-push)):

1. List the refs on `origin`: `git ls-remote origin 'refs/devbench/checkpoint/*'`.
2. For each unit that is `done`, `declined` or removed, delete its ref: `git push origin --delete refs/devbench/checkpoint/<unit id>`.
3. Leave the refs of units still in progress: a fresh clone recovers their saved work from them (see
   [Recovering work in a fresh clone](#recovering-work-in-a-fresh-clone)).

## Decision tree

```
                        +-----------------------+
                        | Need a PR per task?   |
                        +-----------------------+
                          |                  |
                       Yes|                  |No
                          v                  v
            +-------------------------+   +----------------+
            | Need human review per   |   | single-branch +|
            | PR before merge?        |   | defer_pr: true |
            +-------------------------+   +----------------+
              |                |
           Yes|                |No
              v                v
   +-----------------+   +-------------+
   | pause_before_   |   | Multi-PR    |
   | merge: true     |   | (default -- |
   | (#101)          |   | no YAML)    |
   +-----------------+   +-------------+
```

## Multi-PR mode (default)

No YAML required. Each work unit's `git-ops` invocation:

1. Commits to `backlog/<id-lower>` (per-unit branch).
2. Pushes + creates a PR.
3. Waits for green CI.
4. (Optional) polls for PR-bot review feedback per `pr_review_resolution`.
5. Merges the PR (`gh pr merge`, run by the [push broker](#who-can-push)).
6. Updates the parent submodule pointer if `update_submodule: true`.

The work unit transitions `in-progress` -> `done` in one shot.

## Single-branch + defer-PR mode

```yaml
git_ops:
  single_branch: feat/my-batch-branch
  defer_pr: true
```

Every work unit commits to the same branch via `commit_local()` and pushes it
(no PR). After the last work unit completes, run
`devbench git-ops-finalize <repo>` to create the single batch PR for review;
it pushes anything the remote still lacks. See
[Branch pushes in deferred mode](#branch-pushes-in-deferred-mode).

Use when:
- The whole batch must land atomically (interlocking changes).
- One review for the whole epic / feature is more efficient than per-task
  review.
- Per-PR review noise is not worth the bookkeeping cost.

### Branch pushes in deferred mode

In single-branch + defer-PR mode `defer_pr` defers only the PR. After each work-unit commit `devbench git-ops` pushes
the shared branch to `origin` through the push broker, after the same secret scan as every other push, so the work is
on `origin` while the batch runs and not only on the machine that did it. With verification on for the repo, the
commit check still runs before the commit, so before any push.

`devbench git-ops` then prints one JSON line:

```json
{"unit_id": "E1-F1-S1-T1", "mode": "deferred", "branch": "feat/batch", "push": "ok"}
```

`push` is `ok` (pushed, or already up to date), `failed` (see below) or `off` (`git_ops.push_after_commit` is `false`,
which is also what it resolves to under `local_only: true`). A work unit that declares `## Expected Output: none`
makes no commit and prints no JSON line, and its run pushes too, so an orphan-cleanup commit made earlier in the same
run and any earlier unpushed commit reach `origin`. The push is never forced. A branch that is not yet on `origin` is
created there, with no upstream set.

A re-run after a crash between the commit and the push finds nothing to commit and still pushes, so the earlier commit
arrives.

**When the push fails.** The commit is already safe in the local clone, so `git-ops` warns and continues: it logs
`[PUSH_AFTER_COMMIT_FAILED]` with the unit, the branch and git's reason (never the token), appends the same words as an
audit comment before `[COMMIT_DEFERRED]`, prints `"push": "failed"` and exits 0. If Slack notifications are configured
it also sends one warning per 30 minutes (see [Durability warnings](slack-notifications.md#durability-warnings)). The
next unit's push, or `git-ops-finalize`, carries the commit; `git-ops-finalize` fails loudly if `origin` is still
unreachable. A failure here is an unreachable or rejecting `origin`, a missing token, a timeout, no `origin` remote, or
a broker that cannot be reached. This is one of two places where a command that cannot reach the broker does not exit
1; the other is the checkpoint refs on `origin`, where a mirror or a delete that cannot reach the broker logs a warning
instead (see [Checkpoint refs on origin](#checkpoint-refs-on-origin) and
[Checkpoint ref lifecycle](#checkpoint-ref-lifecycle)).
These are not push failures and keep their own routes: a secret found by the push (exit 4, or 1 when the fix budget is
spent; nothing is pushed and `[COMMIT_DEFERRED]` is not written), a scanner problem (exit 1, `[SECRET_SCAN_ERROR]`) and
a refused request (exit 1, `[BROKER_REFUSED]`). A unit with no output that fails to push ends with
`[PUSH_AFTER_COMMIT_FAILED]` as its last `git_ops` comment, so the orchestrator's stop hook treats it as any other
comment that names neither the executor nor a review verdict.

A secret found in an earlier unpushed commit is found by the push's range scan, not by the staged scan. On a unit with
no output the executor cannot fix it (the unit has no files of its own), so the attempts run out and the unit is
blocked for a person; the findings name the commit.

**When `origin` has diverged.** If `origin/<branch>` already holds commits the workspace lacks, the push is rejected
(never forced), every unit warns, and `git-ops-finalize` fails the same way until you reconcile: fetch the branch, put
the local commits on top of it, and run `git-ops` again. Automatic recovery is not built.

**Keeping the branch local.** Set `git_ops.push_after_commit: false` and the branch first reaches `origin` at
`git-ops-finalize`, as before. The key has no environment override and no per-repo override. Modes that open a PR per
unit push regardless of it, because the PR needs the branch. `git-ops-finalize` is unchanged: it scans and asks the
broker to push anything `origin` lacks, and git uploads nothing new when the per-unit pushes succeeded. To keep unpushed
work off `origin` entirely, set `git_ops.push_checkpoints: false` as well: a checkpoint ref carries the unpushed commits
below it (see [Checkpoint refs on origin](#checkpoint-refs-on-origin)).

**Outside an agent session.** `make start-interactive` and your own shell host no broker, so the push is made by the
same process with your own GitHub token, as every other remote operation is there (see [Who can push](#who-can-push)).
Without a token, each unit's push fails and warns; set `git_ops.push_after_commit: false` there to stop the attempts.

### Post-finalize CI watching and failure resolution

After `git-ops-finalize` creates the batch PR it calls
`GitOpsService.wait_for_checks_and_classify(pr_url, repo_path)`, which
wraps `gh pr checks --watch` and classifies the outcome into one of four
`CIResult` values:

- `CIResult.GREEN` -- every check passed. `git-ops-finalize` logs
  `[CI_GREEN]` and returns rc=0. **The PR is left open for human merge
  by default.** When `git_ops.auto_merge: true` is set (requires
  `git_ops.auto_finalize: true`), the orchestrator's auto-merge check
  (SKILL.md step 11c) runs `devbench merge-batch-pr <repo>` (a merge through
  the push broker) automatically once the CI watcher reports GREEN.

- `CIResult.FAILED_KNOWN_TASK(task_id)` -- the failing job's log
  contains exactly one `[E<n>-...-T<n>]` commit marker that traces the
  failure to a single task. `git-ops-finalize` writes a recovery-proposal
  JSON at `<workspace>/.devbench/proposals/<task_id>.json`, transitions
  the named task to `blocked` with a `[CI_FAILED_BATCH_PR] <log_path>`
  audit comment, and returns rc=2. Cascade-cap interaction: if the
  offending task is already at cascade depth N-1 (controlled by
  `orchestrate.max_cascade_depth`), the recovery proposal is skipped and
  the task transitions to blocked with a `[CI_FAILED_CASCADE_CAPPED]` audit
  comment (which the blocked-task classifier resolves to
  `OPERATOR_ACTION_REQUIRED`).

- `CIResult.FAILED_UNKNOWN` -- a failure is detected but cannot be
  attributed to a single task (no marker present, multiple distinct
  markers found, or the job log was unreachable). `git-ops-finalize`
  transitions the most-recent in-review/done task to `blocked` with the
  same `[CI_FAILED_BATCH_PR]` audit comment shape and returns rc=2.

- `CIResult.TIMEOUT` -- `gh pr checks --watch` exceeded the configured
  timeout. `git-ops-finalize` logs `[CI_WATCH_TIMEOUT]` and returns rc=2
  without changing any task statuses; the operator decides the next step.

### Auto-finalize and auto-merge toggles

Two optional boolean knobs control whether the orchestrate skill invokes
`git-ops-finalize` automatically and whether it merges the batch PR after
CI turns green.

| `auto_finalize` | `auto_merge` | Behaviour |
|-----------------|--------------|-----------|
| `false` (default) | `false` (default) | Manual flow preserved: operator runs `devbench git-ops-finalize` by hand; merge is a human decision. |
| `true` | `false` | Orchestrate skill invokes `git-ops-finalize` once every actionable unit reaches a terminal state. PR is created and CI is watched (see [Post-finalize CI watching](#post-finalize-ci-watching-and-failure-resolution)); **not merged** -- merging stays a human decision. |
| `true` | `true` | Same as above; after the CI watcher reports GREEN, the skill runs `devbench merge-batch-pr <repo>`, which merges through the push broker with the resolved `merge_strategy`. Emits `[BATCH_PR_MERGED] <pr_url>` on the orchestrator log. |
| `false` | `true` | **Rejected at config-load time.** `auto_merge: true` requires `auto_finalize: true`. |

Re-entry guards prevent duplicate operations: a marker file at
`<workspace>/.devbench/auto-finalize-fired-<repo>.marker` is written
after a successful finalize; `<workspace>/.devbench/auto-merge-fired-<repo>.marker`
is written after a successful merge. Subsequent orchestrate iterations
short-circuit when the marker is present.

#### Schema-validation rules

The schema rejects the following combinations at config-load time:

- `auto_finalize: true` without `defer_pr: true` -- `auto_finalize` is
  meaningful only in single-PR mode. Validator emits a clear error.
- `auto_finalize: true` + `pause_before_merge: true` -- already mutually
  exclusive via `defer_pr`; the validator enforces this directly.
- `auto_finalize: true` + `local_only: true` -- rejected at config-load
  time; local-only repos have no remote to push to, so git-ops-finalize
  cannot create a PR.
- `auto_merge: true` without `auto_finalize: true` -- rejected; the
  combination is meaningless (no PR would be created to merge).
- `auto_merge: true` + `local_only: true` -- rejected; no remote means
  no PR means nothing to merge.

#### Dependency on the CI watcher (E7)

`auto_merge: true` depends on the CI watcher reporting GREEN before the
merge fires. See [Post-finalize CI watching and failure resolution](#post-finalize-ci-watching-and-failure-resolution)
for the four `CIResult` values and how each affects the merge decision.
When the CI watcher is absent (E7 not yet deployed), `auto_merge: true`
short-circuits with a `[AUTO_MERGE_SKIPPED] no_ci_watcher` audit row and
the operator must merge manually.

## Pause-before-merge mode (#101)

```yaml
git_ops:
  pause_before_merge: true
```

Each work unit's `git-ops` invocation:

1. Commits to `backlog/<id-lower>` (per-unit branch).
2. Pushes + creates a PR.
3. Waits for green CI.
4. (Optional) polls for PR-bot review feedback per `pr_review_resolution`.
5. **Stops here.** Logs `[PR_AWAITING_MERGE]` audit comment, transitions
   the work unit to `in-review`, returns rc=0.

The orchestrator's loop reconciles `in-review` tasks at the top of each
iteration via `devbench check-merge <id>`:

- **PR merged externally** -> promote to `done` via the done-gate.
- **PR closed without merge** -> transition to `blocked` with an audit
  comment.
- **Still open** -> no-op; orchestrator moves on to other actionable
  units.

The orchestrator does NOT block waiting for any single human merge; the
loop keeps processing other actionable units. When the only remaining
non-done units are in-review, the loop prints a status summary naming
"N tasks awaiting human merge" and exits 0.

Use when:
- Per-task PR granularity is needed (each work unit is its own
  reviewable, mergeable GitHub artifact).
- Per-task human review gating is needed (judges + CI alone are
  insufficient; a human must skim the PR before merge).
- Multi-PR mode's auto-merge is too eager; single-branch's batch PR is
  too coarse.

### Configuration overrides

| Layer | Knob |
|-------|------|
| YAML | `git_ops.pause_before_merge: bool` |
| Env | `DEVBENCH_PAUSE_BEFORE_MERGE` (truthy / falsy) |

Both layers compose with the standard env > YAML > default precedence.

## Local-only mode

When the target "repo" has no `origin` remote configured -- typically
because it is a sibling checkout used to capture per-task operational
evidence (AWS teardown logs, audit artefacts, scheduled-job output)
rather than to host application source code -- set:

```yaml
git_ops:
  single_branch: feat/<workspace-name>
  defer_pr: true
  local_only: true
repos:
  org/repo:
    default_branch: main   # required: no origin/HEAD fallback exists
    checkout_directory: <local-folder>
```

What changes vs. single-branch + defer-PR mode:

- `ensure-branch` does **not** call `git fetch origin`. The work-unit
  branch is created off the **local** default branch
  (`refs/heads/<default_branch>`).
- `git-ops` commits locally only -- no push (`push_after_commit` resolves to
  `false` under `local_only`), no PR, no CI wait, no `git-ops-finalize` step.
- `commit_and_push`, `push_branch`, `create_tag`, `checkout_default_branch`, `delete_remote_checkpoint`,
  `rebase_and_force_push` and `mirror_checkpoints` are guarded -- calling any of them under
  `local_only: true` raises a clear `RuntimeError`. Defense-in-depth
  against future refactors.
- No push exists, so there is no secret scan: `git-ops` commits with no staged scan,
  and gitleaks does not need to be installed. See
  [Secret scan before every push](#secret-scan-before-every-push).
- No broker is hosted and no token is needed: `devbench start` neither starts a push broker nor reads a
  GitHub token. See [Who can push](#who-can-push).
- The pre-flight `devbench check` inverts its origin assertion: it
  REQUIRES the absence of an `origin` remote and flags any target repo
  that has one as misconfigured. Neither `devbench check` nor `devbench start`
  looks for gitleaks, git 2.44 or the token's push permission (`permissions.push`).

When to choose this mode:

- The work is operational, not application-code authoring -- AWS
  resource teardowns, evidence-capture audits, scheduled
  administrative ops.
- The output is a per-task artefact file committed to a local
  history; nobody reviews PRs because there are none.
- See [`operational-work.md`](operational-work.md) for an end-to-end
  walkthrough of structuring such a backlog.

### Configuration overrides

| Layer | Knob |
|-------|------|
| YAML | `git_ops.local_only: bool` |

There is no environment-variable override for `local_only`; the flag
declares an intent about the workspace's target repo, not a per-run
behavior.

## Verification before every commit

With [`verification.enabled`](devbench-yaml-reference.md#verification----run-each-gate-once-per-code-state) on for a
repository, the tree that `git-ops` and `git-ops-finalize` are about to commit must have a passing `full` tier record
before anything is committed or pushed, in every mode. In deferred mode each unit's `git-ops` commit checks the tree of
that commit and `git-ops-finalize` checks the batch commit; under `git_ops.local_only: true` the check still runs,
because the commit is made. The check runs after the files are staged and before the staged secret scan below, and a
refusal exits 1 with an audit comment that starts with `[VERIFICATION_REFUSED]`. With the feature off, nothing changes.
See [Before every commit](verification.md#before-every-commit).

## Secret scan before every push

Nothing devbench pushes leaves the machine without a local scan of exactly the content it would upload.
The scan runs the pinned `gitleaks` and fails closed: any doubt stops the push. It applies in every mode
except `git_ops.local_only: true`, which pushes nothing and so needs neither the scan nor the scanner.

### What is scanned

| Operation | What is scanned before anything is uploaded |
|---|---|
| The commit in `git-ops` and `git-ops-finalize` | The **staged** changes, after staging and before `git commit`. A secret stays out of local history in the common case; the range scan below is the guarantee. Not run under `git_ops.local_only: true`, which pushes nothing. |
| Every branch push (`git-ops`, `git-ops-finalize`) | The commits the server lacks, plus every one of their commit messages. |
| An annotated tag | The tag message and the message of every tag it points to, even when the commit at the end is already on the server (a tag that ends at a tree or a blob is refused), then the commits the tag would upload. The broker does this in its staging repository. |
| The rebase and lease push after a merge conflict | The rebased branch, after the rebase and before the push. |
| A checkpoint mirror (`mirror_checkpoints`) | The snapshot commit and every unpushed commit below it, plus all of their commit messages. The broker scans them in its staging repository and the caller makes no scan of its own. A finding, a merge commit among the unpushed commits, or a scanner that is missing or cannot be trusted refuses the mirror: see [Checkpoint refs on origin](#checkpoint-refs-on-origin). |
| A pull request | The title and body, which are free text sent to the GitHub API. Reusing an open pull request sends no text and needs no scan. |
| A review-thread reply (`pr-reply`) | The reply text, by the caller and again by the broker. A finding exits 1 with `[SECRET_SCAN_BLOCKED] source=pr-text` and posts nothing. |

### How the range is computed

1. `git ls-remote` of the remote (run by the push broker) lists every object the server advertises. Local
   remote-tracking refs are never trusted, because they go stale after a remote deletion. Advertised ids the
   repository being scanned does not hold are dropped, since they cannot be negotiated.
2. The new commits are those reachable from the pushed ref and from none of the advertised ids. A merge
   commit in that range is refused: gitleaks scans patches, and a merge's conflict resolution has none.
3. gitleaks scans the range, and devbench requires the number of commits it reports to equal the number of
   new commits. gitleaks exits 0 with `0 commits scanned` when a revision does not resolve, so a clean exit
   alone proves nothing.
4. Every commit message in the range is scanned in one `gitleaks stdin` run.
5. Right before the push, each pushed ref is resolved again and must still name the object that was
   scanned, so nothing changes between the check and the push.

Two methods of `GitOpsService` ask for an upload, and each asks the push broker for a typed request, never a `git push`
argument list: `_push` (a `branch`, `tag` or `lease` push of one named ref) and `mirror_checkpoints` (the checkpoint
refs of the unit ids it is given, and nothing else). `GitOpsService._git` refuses every remote subcommand (`push`,
`fetch`, `pull`, `ls-remote`, `clone`); the one
form it routes is the delete of a checkpoint ref (`origin --delete` of `refs/devbench/checkpoint/<id>`), which
uploads nothing and goes to the broker's `delete_checkpoint`. The scan in `git-ops` and `git-ops-finalize` is
early feedback: the broker repeats it in its staging repository before anything is uploaded
([Who can push](#who-can-push)). A branch already up to date on the server has nothing new to scan: the gate
still verifies the scanner, then skips the scan and returns a receipt for zero commits.

### What a repository cannot change

devbench runs gitleaks with its own rules and a fixed set of flags. The target repository's
`.gitleaks.toml`, `.gitleaksignore` and `gitleaks:allow` comments have no effect on the scan: devbench
passes its own rules file, scans a view of the repository that holds only its git history (gitleaks reads
an ignore file from the scanned directory whatever its flags say), turns the `gitleaks:allow` comment off,
and drops every `GITLEAKS_*` environment variable before the scanner starts.

The packaged rules are the pinned version's built-in rules and nothing else. To add rules or allowlists,
create the operator-owned file `<workspace>/backlog/config/gitleaks.toml`. It replaces the packaged rules,
and devbench refuses it (`SecretScanUnavailable`) unless it sets `useDefault = true` under an `[extend]` table,
so the built-in rules stay in force. A top-level `useDefault = true` is refused. A zero-byte file counts as no file: on
Linux the sandbox that keeps agents from writing this path binds an empty placeholder over it while a session runs,
the runtime removes the placeholder when the commands end, and one that a killed session leaves behind changes
nothing. A file that holds only blank lines or comments is still refused. Start the file with:

```toml
[extend]
useDefault = true
```

and add your own `[[rules]]` or allowlists after it.
Under `devbench start` the sandbox denies writes to this file by agent commands and by the file tools; under
`make start-interactive` nothing does, and the work-unit write guard allows writes under `backlog/config/`. Review a
change to it as you would a change to any security policy.

### When the scan stops a push

| Outcome | Exit | Audit comment |
|---|---|---|
| A finding in staged changes, unpushed commits or their commit messages, with the fix budget not spent | 4 | `[SECRET_SCAN_FAIL] attempt=<n>/3 source=<staged, push-range or commit-message> findings=<path>: <entries>`, at most 20 entries; see [When a secret is found](#when-a-secret-is-found) |
| The same finding once the fix budget is spent | 1 | `[BLOCKED] [SECRET_SCAN_BLOCKED] [RETRY_BUDGET_EXHAUSTED] source=<s> findings=<path>: <entries>`, at most 20 entries |
| A finding in pull request text, which the executor cannot fix | 1 | `[SECRET_SCAN_BLOCKED] source=pr-text: <entries>`, at most 20 entries |
| gitleaks is absent, another version, or the operator rules are unusable | 1 | `[SECRET_SCAN_ERROR] ...`, naming the pinned version and `docs/zero-to-ready.md` |
| An unexpected exit code, an unreadable report, a commit-count mismatch, a merge commit in the range, a timeout | 1 | `[SECRET_SCAN_ERROR] ...`, with no scanner output |

Each entry is `<rule> <file>:<line>`, or `<rule> line <n>` for a commit message or pull request text, which
have no file. A finding in a commit adds `@<commit>`, the first seven characters of its id. Entries are
separated by `;`, and after 20 the comment ends with `and <n> more`.

Nothing is pushed in any of these cases. `git-ops-finalize` has no unit to send a finding back to, so it
records a `[SECRET_SCAN_BLOCKED]` comment on the most recent in-review or done unit and exits 1 for a finding
of any kind; it never returns 4.

### When a secret is found

A finding in the staged changes or in an unpushed commit goes to the executor, not to a human: `git-ops` returns
exit `4`, the orchestrator re-invokes the executor, and `git-ops` runs again. The loop copies the CI-failure
loop (exit `2`) with its own tag, exit code and budget.

1. **Exit `4`.** `git-ops` writes the findings file, appends
   `[SECRET_SCAN_FAIL] attempt=<n>/3 source=<s> findings=<path>: <entries>` to the unit, prints
   `{"unit_id", "secret_scan_retry": true, "attempt", "max_attempts", "findings_path", "history_rewrite_required"}`
   and exits `4`. Nothing is pushed. A staged finding leaves no commit, because the staged scan runs before the
   commit; a push-range or commit-message finding concerns commits that already exist locally, including the
   one this run just made.
2. **The findings file** is `.devbench/secret-findings/<id>-<n>.json` under the workspace root. It holds
   `unit_id`, `attempt`, `max_attempts`, `source`, `history_rewrite_required` and `findings`, one entry per
   finding with `rule_id`, `file`, `line` and `commit`: rule, file, line and commit only. It never holds the
   secret, the match, the commit message, the author or the email.
3. **The executor removes the secret** from the working tree and stages the fix by Manifest. The four review
   judges then re-review the change and the security reviewer runs a second security review (the one exception
   to "once per work unit"), and `git-ops` runs again.
4. **The budget is three attempts** (`SECRET_FIX_MAX_ATTEMPTS`, a budget of its own, not the shared
   `MAX_RETRY_ATTEMPTS`). The fourth finding for the same unit appends `[BLOCKED] [SECRET_SCAN_BLOCKED] [RETRY_BUDGET_EXHAUSTED] ...` and
   exits `1`, and the unit is blocked for a human. `git-ops-finalize` keeps exit `1` for every finding: it has no
   unit to send a finding back to.

**False positives.** If the finding is not a secret (a test fixture, a hash, a public example) the executor
changes nothing and appends `[SECRET_FALSE_POSITIVE_SUSPECTED] <rule_id> <file>:<line>: <reason>`. The next
`git-ops` run blocks the unit with `[BLOCKED] [SECRET_FALSE_POSITIVE]` and exits `1`: a human decides. Add an
allowlist for the finding to the operator rules `backlog/config/gitleaks.toml`
([its required form](#what-a-repository-cannot-change)), then run
`uv run --locked devbench set-status <id> in-queue`. Each suspicion blocks once. Afterwards `git-ops` scans with
the operator's rules: a clean scan pushes, and a finding that remains is the next attempt.

**Forbidden suppressions.** While the unit has an unresolved finding (a `[SECRET_SCAN_FAIL]` newer than the last
`[BRANCH_PUSHED]`, `[PR_MERGED]` or `[COMMIT_DEFERRED]`), a fix that silences the finding instead of removing
the secret is refused. A staged diff that adds `gitleaks:allow`, or stages `.gitleaks.toml`, `.gitleaksignore` or
any path under `backlog/config/`, blocks the unit with `[BLOCKED] [SECRET_FIX_FORBIDDEN] <paths>`, and nothing is
committed. Without an unresolved finding, staging `.gitleaks.toml` is an ordinary change. devbench's own scan
ignores all of them anyway ([What a repository cannot change](#what-a-repository-cannot-change)); the refusal
stops the executor from believing it fixed something.

**History folding.** A secret in a commit that already exists (`history_rewrite_required: true`) is not removed
by a new commit on top. When `git-ops` re-runs it folds the staged fix into the oldest flagged commit before
the normal commit: `git commit --fixup=<commit>`, then `git rebase --autosquash <boundary>`, where the boundary is
the commit directly below the unpushed commits (non-interactive; git 2.44 or later). It appends
`[SECRET_HISTORY_REWRITTEN] <n> commit(s) from <boundary7>` (the first seven characters of the boundary commit),
then rescans: a finding that remains is the next attempt, and a clean scan lets the push proceed as a
fast-forward because those commits were never on the remote. It never uses `--amend`, `--force`, `-i`, `reset --hard` or `filter-branch`. It refuses
before any rebase when HEAD is off the branch, a flagged commit is already on the remote, the range holds a merge
commit, tracked files have unstaged changes, or no fix is staged. A conflict (a later commit edits the same lines)
aborts the rebase and moves the branch back with `reset --soft`, keeping the fix staged. Each refusal appends
`[SECRET_HISTORY_REWRITE_FAILED] <reason>` and exits `1`. The old commits stay in the local reflog only.

### Redaction

A finding carries rule, file, line and commit only. gitleaks runs with `--redact`, and devbench discards its
output after reading the commit count, so the secret value, the match, the commit message, the author and
the email never reach a log, an audit comment, stdout, stderr or a file.

The git wrapper writes none of these values to a log record at any level, DEBUG included. It logs the text
that a git command printed only for `rev-parse`, `rev-list` and `status`, which print object ids, branch
names and paths, and only the length of what every other command printed, so the commit messages that the
scan reads and the staged diffs that the check for forbidden suppressions reads are not logged. It logs the
value of `-m`, `--message`, `--author` and `--trailer` as its length too, and names it the same way in the
error text of a failed command. Git's own error text is not filtered: when a git command fails, its standard
error is kept in the error text and in the reason that some warnings show, so text that a hook or a filter
of the repository printed can reach a log there.

### Requirements and preflight

`devbench check` and `devbench start` verify, before anything runs, that gitleaks at the pinned version is
on `PATH`, that git is 2.44 or later, and that the GitHub token can push (`permissions.push`). Each failure
exits 1 with the fix; `start` exits before it launches the SDK. The token is read from the token file or
`GH_TOKEN` ([GitHub token](cli-reference.md#github-token)); with neither, `start` exits 1 with
`<repo>: GitHub token not found...`. The token is checked with one `gh api` call
per configured repo, each bounded by `DEVBENCH_CHECK_GH_API_TIMEOUT` (seconds). When the operator rules file
`backlog/config/gitleaks.toml` exists, both commands also refuse it unless it has the form described in
[What a repository cannot change](#what-a-repository-cannot-change).
Install the scanner with `make install-gitleaks` in the devbench checkout
([install gitleaks](zero-to-ready.md#install-gitleaks)).
Under `git_ops.local_only: true` none of this is checked.

### Why repository hooks are not the guarantee

Repository hooks do not run everywhere: an operator's global `core.hooksPath` means a repository's own hooks
never run on that machine, checkpoint snapshots are written without `git commit` and so bypass every hook,
and a contributor can skip a hook. They remain early warning ([secret-scanning.md](secret-scanning.md)),
not the guarantee.

### GitHub push protection is a backstop

GitHub push protection covers only a subset of provider patterns and skips very large pushes. It stays on
as a backstop for what the local scan cannot see; the local scan is the guarantee.

### Agents never push

The `guard-destructive-git.sh` hook refuses every agent `git push`, also with
`DEVBENCH_ALLOW_DESTRUCTIVE_GIT=1`. Pushes belong to `uv run --locked devbench git-ops <id>`, which scans
every push for secrets. A pattern guard cannot see a push hidden inside a script, so this is a first line
of defence, not a sandbox. [Who can push](#who-can-push) says what stands behind it.

### Who can push

Only the push broker pushes. `devbench start` hosts it: a Python component that runs in the `start` process,
which reads the GitHub token once ([where the token comes from](cli-reference.md#github-token)), holds it in
memory and performs every remote git and `gh` operation as a typed request (`git-ops`, `git-ops-finalize`,
`check-merge`, `merge-batch-pr` and `pr-reply` all call it; see
[Push broker and agent isolation](architecture.md#push-broker-and-agent-isolation) for the operations and the
transport). For requests that reach the broker, agents have no push path of their own through devbench, and
they can ask for only the fixed operations, built from a repository name devbench is configured for and a
branch or ID that passes its pattern check. The broker checks the shape and the repository, not the intent: a
holder of the per-run key can request any typed operation, including a `lease` push of any branch and the
merge of any pull request with any of the three strategies.

A push is safe against what an agent can plant in the checkout it writes:

- The broker fetches the ref from the checkout into its own **staging repository** (under
  `$XDG_STATE_HOME/devbench/push-staging/`, see [Broker state directory](cli-reference.md#broker-state-directory)) and pushes from there. A
  `pre-push` hook, `core.fsmonitor`, `url.<base>.insteadOf` or `remote.origin.pushurl` in the checkout never
  runs and never redirects the push, and the remote URL is built from the repo name, never read from the
  checkout.
- The broker scans in staging with the gitleaks it verified when it started. For requests that reach the
  broker, a fake `gitleaks` first on an agent's `PATH`, even one that always reports clean, changes nothing:
  the agent's own scan is early feedback, and the broker repeats it.
- The broker pushes the object id it scanned, not a ref name, so a ref that moves after the scan changes
  nothing. For an annotated tag it also scans the tag's message and the message of every tag it points to.

Inside an agent session `DEVBENCH_BROKER_SOCKET` is set, and a command that cannot reach the broker exits 1
with `[BROKER_UNAVAILABLE] <socket>: <reason>`; nothing falls back to a direct `git` or `gh` call. The two
exceptions are the branch push after a deferred commit, which warns instead (see
[Branch pushes in deferred mode](#branch-pushes-in-deferred-mode)), and the checkpoint refs on origin: a mirror or a
delete that fails logs a warning and never stops a claim, a stop, a block or a terminal transition (see
[Checkpoint refs on origin](#checkpoint-refs-on-origin) and [Checkpoint ref lifecycle](#checkpoint-ref-lifecycle)).
The same holds for `devbench log-tdd` and for the start of a quota wait: a checkpoint or mirror that fails there is a
warning in the log and never changes what the command prints, its exit code or the wait.
Outside a session (your own shell, `devbench start` itself, and `make start-interactive`, which hosts no broker) the
same operations run in process with your token.

**Agent sessions hold no push credential.** `devbench start` runs every agent tier (the orchestrator, the executor,
the judges, the security reviewer and any subagent) in the operating system sandbox of Claude Code (bubblewrap on
Linux, Seatbelt on macOS) with a policy that you cannot configure away: the locations where a GitHub credential
lives are hidden from agent commands and from the file tools, `api.github.com` and `uploads.github.com` are denied,
and writes are limited to the workspace, each repository checkout, the temp directory, the tool caches and the paths
in [`agent_sandbox.allow_write`](devbench-yaml-reference.md#agent_sandbox----extra-writable-paths-for-agent-sessions).
`github.com` itself stays reachable, so public clones and release downloads work. GitHub refuses every
unauthenticated push and the broker is the only holder of the token, so a push hidden in a script fails with an
authentication error. An agent that unsets `DEVBENCH_BROKER_SOCKET` gets the in-process path, which has no token to
read and no route to the GitHub API in an agent session, so it fails before any remote operation. Under
`git_ops.local_only: true` no broker starts and the sandbox still applies. The socket proof still runs.

The agent environment carries no credential variable. `devbench start` asks Claude Code to remove `GH_TOKEN`,
`GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN`, `GITHUB_ENTERPRISE_TOKEN`, the token file variable
([GitHub token](cli-reference.md#github-token)), `GIT_ASKPASS`, `SSH_ASKPASS`, `SSH_AUTH_SOCK`,
`GCM_CREDENTIAL_STORE`, `REMOTE_CONTAINERS_IPC`, `VSCODE_GIT_IPC_HANDLE` and every `VSCODE_GIT_ASKPASS_*` variable
from the commands agents run, and it empties them in the agent process, so a `GH_TOKEN` you exported before `start`
does not reach agents (the broker still reads it). `GIT_TERMINAL_PROMPT=0` makes a push without a credential fail at
once, and `DOCKER_CONFIG` names an empty directory made for the run, so the Docker CLI reads none of your registry
logins. `start` adds `DEVBENCH_BROKER_SOCKET` and `DEVBENCH_BROKER_KEY`; the key only unlocks the typed operations
and is not a GitHub credential.

**What agent commands and the file tools cannot read.** These locations are hidden: an agent command sees an empty
directory or no file there, and the file tools have a deny rule for each.

- The token file ([GitHub token](cli-reference.md#github-token)).
- `~/.config/gh`, `~/.git-credentials`, `~/.config/git/credentials`, `~/.netrc`, `~/.ssh`, `~/.gcm`,
  `~/.docker/config.json`, `~/.local/share/gh` and `~/Library/Keychains`.
- `$XDG_RUNTIME_DIR` (when it is set to an absolute path), `/var/run/docker.sock` and `/run/docker.sock`.
- The daemon directories of the other Docker runtimes: `~/.docker/run`, `~/.colima`, `~/.orbstack/run` and `~/.rd`.
- The socket directories of git's credential cache: `~/.git-credential-cache`, `~/.cache/git/credential` and
  `$XDG_CACHE_HOME/git/credential` (when that variable is set to an absolute path).
- The sockets that `SSH_AUTH_SOCK`, `REMOTE_CONTAINERS_IPC` and `VSCODE_GIT_IPC_HANDLE` name in the environment of
  `devbench start` (each when it is set to an absolute path).

**Sockets on Linux.** On Linux, agent commands get empty private views of `/tmp`, the system temp directory and
`/run/user/<uid>`, so the sockets that an editor, tmux or an ssh-agent forwarding setup keep there are not visible to
them, whenever those sockets were made. At every start devbench proves this from inside the sandbox: a socket made
before the sandbox started and one made after it was running, an abstract-namespace socket, a loopback TCP port
(directly and through the network proxy) and, when it names an existing socket, your `SSH_AUTH_SOCK` socket, wherever it
is, must all fail to connect, and `devbench start` refuses to run when one connects, naming it, or when the proof cannot
run, naming the reason. The proof runs the sandbox runtime 0.0.69 (`srt`) on Node.js, which `devbench check` and
`devbench start` require on Linux like `bwrap` and `socat`
([Agent sandbox on Linux](zero-to-ready.md#agent-sandbox-on-linux)).

**What they cannot write**, besides everything outside the writable paths above: the broker's
[staging root](cli-reference.md#broker-state-directory) and run directory, `backlog/config/gitleaks.toml`,
`~/.gitconfig` and `~/.config/git/config` (`$XDG_CONFIG_HOME/git/config` when that variable is set to an absolute
path). `agent_sandbox.allow_write` refuses a path over any of these.

The guarantee is for `devbench start`; `make start-interactive` runs Claude Code with no sandbox and no broker.

**Before an agent starts.** `devbench check` and `devbench start` also scan what an agent session can read for a
GitHub token with the pinned gitleaks, and refuse to run when they find one. The candidates are the workspace, each
repository checkout, the devbench checkout itself (`DEVBENCH_PROJECT_ROOT` when set, otherwise the checkout the
package runs from; a wheel install has none to sweep), `~/.config`, the files directly in `$HOME` whose names start
with a dot, and the agent environment after the removal above. The hidden locations are left out, and a repository
cannot add an exclusion. Only a rule whose id starts with `github-` stops the run; another rule, such as an AWS key,
does not. A finding prints `GitHub credential readable by agent sessions: <path or ENV:NAME> (<rule_id>). Move it to
GH_TOKEN_FILE or another hidden location (docs/git-ops-modes.md#who-can-push).` with the absolute path, and logs
`[AGENT_CREDENTIAL_FOUND] <path or ENV:NAME> rule=<rule_id>`; the value is never printed. Move the token into the
token file ([GitHub token](cli-reference.md#github-token)) or another hidden location to clear a finding. A
`.gitleaksignore` at the root of a candidate cannot hide a finding: an entry of the directory form (no commit) for a
`github-*` rule is itself a finding, `a .gitleaksignore entry hides a GitHub credential finding from the sweep:
<path>. Remove the entry, or move the credential to GH_TOKEN_FILE or another hidden location
(docs/git-ops-modes.md#who-can-push).`, logged as `[AGENT_CREDENTIAL_FOUND] <path> rule=gitleaksignore`; entries in
the commit form and entries for other rules are left alone. Under `git_ops.local_only: true` the sweep does not run,
and the hidden locations still apply.

**Dev Containers.** Before you run `devbench start` in a Dev Container, turn off the git credential forwarding of VS
Code: set `chat.agentHost.devContainer.credentialForwarding.enabled` to false. VS Code documents that setting, and
with it off the container keeps only your git user name and email. The Dev Containers extension also writes a
credential helper into the git configuration of the container, and no documentation this project knows says which
setting, if any, stops that: run `git config --show-origin --get-all credential.helper` in the container and remove
any helper that is not yours. The sandbox hides the sockets that `REMOTE_CONTAINERS_IPC`, `VSCODE_GIT_IPC_HANDLE` and
`SSH_AUTH_SOCK` name from agent commands, and on Linux it also gives them empty private views of the temp directories
where such sockets usually are (see the limits below).

These limits remain, because agents and the broker run as the same operating-system user:

- `git`, `gh` and the credential helper's `sh` are found through the `PATH` of `devbench start`. An agent that can
  write a directory on it can run its own `git` with the token: the Edit and Write tools reach any directory your
  user can write, and Bash reaches every writable directory that can hold an executable you run later: the tool
  caches the sandbox allows (`~/.cache`, `~/.local/share/uv`, `~/.npm`, `~/.cargo`, `~/go`, `~/.asdf`) and the temp
  directory. Keep those directories off that `PATH` until the broker resolves the executables when it starts. `check`
  and `start` also find `node` and `srt` through that `PATH` and run them outside the sandbox, so the same rule holds
  for them.
- The broker pins the scanner's path and version, not its bytes.
- The token is in the environment of the running `git` and `gh` children, so a same-user process outside the sandbox
  can see it for the life of each request. On Linux a sandboxed command sees no other process; on macOS the sandbox is
  not shown to hide them.
- Stopping the broker does not cancel a request that is already running.
- The [staging root](cli-reference.md#broker-state-directory) is created mode 0700 and the run directory mode 0755 (narrowed by the umask); a directory
  that already exists is left as found.
- The file tools run outside the sandbox. Deny rules cover the hidden locations, the broker's directories, the git
  configuration files and the whole of `/proc` (where the environment of every process of yours can be read); Grep
  and Glob apply `Read` rules on a best-effort basis, and any other path is as writable to Edit and Write as it is to
  you.
- `orchestrate.inherit_user_settings: true` loads your settings, hooks and MCP servers, which run outside the
  sandbox, so the guarantee does not hold under it.
- On Linux a sandboxed command can connect to a Unix socket outside the three directories that devbench hides, if it
  can see the path. The proof tries only the one socket `SSH_AUTH_SOCK` names, wherever it is. A file that an agent
  command writes directly into `/tmp` lasts for that command only, so use `TMPDIR`, which devbench points at a per-run
  directory. The hidden views are memory backed, and a command can fill memory with what it writes there. The proof
  covers the runtime found on `PATH` and the configuration devbench hands it, not the copy inside the Claude Code CLI.
  Agent commands can reach any network host that the permission mode allows, except the loopback names `localhost` and
  `127.0.0.1`, which devbench denies, so other loopback addresses and other names for loopback are not denied by name.
  A BuildKit step that a container build runs with host networking is not held to that denial
  ([Docker for agents](zero-to-ready.md#docker-for-agents)).
- A hidden location that does not exist when a command starts is not hidden from that command. A daemon that you start
  while an agent command is running, behind a path that did not exist when the command started (for example a Docker
  socket in a directory that the Docker runtime makes later), can be reached by that command; devbench creates git's
  credential cache directories itself, empty and owner-only, before the first command, so the credential cache is not
  affected. Every command that starts after the location exists has it hidden. If `start` cannot make one of those
  directories it exits 1 and names it.
- A `start` that is killed while it proves the hidden sockets can leave a `devbench-canary-<run id>` directory,
  holding only sockets, in one of the hidden directories or in git's credential cache directory; remove it by hand.
- `agent_sandbox.allow_write` refuses a path over a credential location, the broker's directories and the git
  configuration files, and, on Linux, an entry that equals or contains a directory that agent commands see as an empty
  private view, and nothing else: a directory on your `PATH`, a shell startup file or an autostart directory
  is accepted. An agent can edit `backlog/config/devbench.yaml`, which holds the key, so review a change to it.
- The sandbox runtime also refuses agent writes to shell startup files, the project settings of Claude Code,
  `.mcp.json`, `.vscode` and the `.git/config` and `.git/hooks` of a checkout, but only under the directory
  `devbench start` was run from. Run it from the workspace root, or treat those files as writable. That refusal covers
  agent commands, not containers: a container started through the Docker proxy with a read-write bind of a checkout, or
  of the workspace's own `.mcp.json`, `.vscode` or Claude Code project settings, can write them
  ([Docker for agents](zero-to-ready.md#docker-for-agents)).
- A token kept outside the candidates of the sweep (`/etc`, other directories under `~/.local`, a mounted volume) is
  not found.

## See also

- [ADR-13](adr/13-pause-before-merge.md) -- pause-before-merge design
  decision + consequences.
- [`operational-work.md`](operational-work.md) -- end-to-end pattern for
  using devbench to drive non-code operational work under
  `local_only: true`.
- [`plugin/devbench-orchestrate/skills/orchestrate/SKILL.md`](../plugin/devbench-orchestrate/skills/orchestrate/SKILL.md) -- step 1b reconciliation
  loop and step 8 mode dispatch.
- [`docs/cli-reference.md`](cli-reference.md) -- the `git-ops` and
  `check-merge` command references.
- [`secret-scanning.md`](secret-scanning.md) -- the four secret-scanning layers and the gitleaks
  pin and bump procedure.
