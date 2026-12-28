# Verification: run each gate once per code state

`devbench run-verification <unit-id> --tier fast|full [--no-cache]` runs a declared tier of commands once for the exact
code state of a unit's repository and keeps the outcome as a record. Asked again for the same state, by the same unit or
another, it reads the record instead of running the commands. Callers that ask at the same moment share one run.

The feature is off by default. With the `verification:` section absent, or `enabled: false`, no command runs and no file
is written. With the feature off, three things differ: `run-verification` is listed; `log-tdd`, `log-comment` and
`log-verdict` refuse text that contains `[VERIFICATION_RUN]`; and `config-resolve` accepts `verification` and lists it
among the valid fields. Everything else is unchanged.

- [Configuration](#configuration)
- [Code state and key](#code-state-and-key)
- [Records](#records)
- [What a result means](#what-a-result-means)
- [One run per key, and recovery](#one-run-per-key-and-recovery)
- [Changes made while a tier runs](#changes-made-while-a-tier-runs)
- [The command and its marker](#the-command-and-its-marker)
- [Audit evidence, not tamper-proof](#audit-evidence-not-tamper-proof)
- [Limits](#limits)

## Configuration

Every key is described once, in [`verification:` of the yaml reference](devbench-yaml-reference.md#verification----run-each-gate-once-per-code-state).
devbench runs only the commands a workspace declares and knows nothing about the tools behind them.

## Code state and key

A code state is two git tree ids of the whole repository that contains the unit's checkout:

- the staged tree, `git write-tree` of the index;
- the worktree tree, which is what `git add -A` would stage: the index, the working-tree edits and the untracked files
  that are not ignored.

Both are computed on a private copy of the real index, handed to git through the `GIT_INDEX_FILE` variable in the
environment of the git commands only. The real index and the working tree are never written, and the process
environment is never changed. Trees are written to the object store, and so is one loose blob for each modified or
untracked, unignored file, once per distinct content. A large untracked file that is not ignored is copied into the
object store each time its content changes. `git gc` removes these objects only after `gc.pruneExpire`, two weeks by
default. An index with unmerged paths is refused, naming them.

Left out of the worktree tree, because they are not code: devbench's own state (`.devbench/`, `.devbench-worktrees/`,
`hook-logs.jsonl`, the orchestrator log, the backlog index and the backlog directory) wherever they lie inside the
repository. `exclude` globs leave out of the key the untracked files and the unstaged changes under them. A tracked path
under a glob keeps its staged version in the key, so staging an edit changes the key.

The key is the SHA-256 of a canonical JSON document (sorted keys, compact separators) of:

- `key_version`, which is 1; any change to this list raises it, so an old record never matches silently;
- `repo`, the canonical `org/repo` name, and `tier`;
- the worktree tree;
- the commands, as the SHA-256 of the canonical JSON array of the declared strings; their order counts;
- `key_files`, each repository-relative path with the SHA-256 of its contents, or `null` when the file is absent, which
  differs from the digest of an empty file;
- the declared `exclude` globs, as the SHA-256 of the sorted list.

Not in the key: the unit, the branch, the HEAD commit, the host, the devbench version, the timeouts and the staged tree
(which a record keeps). A record made for one unit therefore serves any other unit on the same code state.

## Records

A key has a directory, `.devbench/verification-records/<key>/`, in the workspace:

| File | Holds |
|------|-------|
| `lock` | The lock file of the key (see below). |
| `running.json` | A marker that exists only while a run is live. |
| `NNNN.json` | The record of attempt `NNNN`, counted from `0001`. |
| `NNNN.log` | What the commands of that attempt printed, written as they ran. |

A record is written once: to a temporary name, then linked to its final name, which fails if the name is taken, and made
read-only (mode `0444`). A reader sees no record or a whole one. devbench never rewrites or deletes a record or a log.
A reader checks every field of a record for its kind, that `key` equals the directory name and that `log` names the log
of the record's own attempt, and raises naming the file and the field for anything else; it ignores only a file whose
name is not that of a record. A `running.json` is checked the same way. To clear such a refusal, fix or remove the named file:
devbench never deletes a record.

`record_version` is 1. The fields of a record:

| Field | Meaning |
|-------|---------|
| `record_version` | The layout version of the record. |
| `key` | The full key, which is the directory name. |
| `key_version` | The key composition version. |
| `repo` | The canonical `org/repo` name. |
| `tier` | `fast` or `full`. |
| `key_components` | `staged_tree`, `worktree_tree`, `commands_sha256`, `key_files` (path and digest) and `exclude_sha256`, so a reader can see why two runs did not share a key. |
| `commands` | The commands that were declared. |
| `result` | `pass`, `fail` or `aborted`. |
| `abort_reason` | `null`, or `timeout`, `state_changed`, `runner_died`, `interrupted` or `crashed`. |
| `exit_code` | The exit code of the command that ended the tier; `null` when the run was aborted by something other than a change of state. |
| `failed_command_index` | The index of the first command that exited non-zero, else `null`. |
| `drift_paths` | The paths that changed during a `state_changed` run, at most 20. |
| `orphan_possible` | `true` when a `runner_died` record found its command's process group still alive. |
| `started_at` | When the attempt started, UTC ISO 8601. |
| `ended_at` | When the attempt ended, UTC ISO 8601. |
| `duration_seconds` | How long the attempt ran, on a monotonic clock (a `runner_died` record: wall clock). |
| `log` | The path of the log relative to the records directory. |
| `unit_id` | The unit that ran the attempt. |
| `host_load_start` | The 1, 5 and 15 minute load averages when the attempt started. |
| `devbench_version` | The devbench version that wrote the record. |

## What a result means

1. The decisive record of a key is its newest record whose result is `pass` or `fail`. An `aborted` record never
   satisfies a caller and never overrides a decisive one.
2. A decisive `pass` is served without taking the lock (`cached: true`).
3. A decisive `fail` is served as evidence without a run, so a failing state is not re-run by every caller. The output
   says how to force a run (`--no-cache`).
4. With nothing decisive, the caller takes the lock and runs the tier.
5. `--no-cache` skips completed records and runs the tier. A run already in flight is shared, not repeated. Every run
   writes a new record, so the first failure stays in the trail.
6. A caller that waited for the lock returns the newest record written while it waited, whatever its result, even
   `aborted`: N callers waiting on a failing or timing-out run cause one run, not N. A caller that finds no record newer
   than the one it saw when it arrived runs the tier.

A `fail` after a `pass` on the same key is a disagreement between runs of the same code, which means a flaky or
non-hermetic suite.

## One run per key, and recovery

The lock is a kernel `flock` on `<key>/lock`, so it is released when its holder dies, however it dies. Different keys
use different lock files and never wait for each other. A caller waits for the lock for a bounded time
([how long](cli-reference.md#run-verification)), then reports that the run is still going.

The runner holds the lock, writes `running.json` (start time, unit, tier, the runner's process id for audit, the load,
and the process group of the command it is running), runs, writes the record, removes the marker and releases the lock.
A caller that gets the lock and finds `running.json` knows the holder died: it writes an `aborted` record with
`abort_reason: runner_died`, and `orphan_possible: true` when the recorded process group still has members, removes the
marker and goes on as an ordinary caller. The reaper never signals a process: a group can outlive its runner and a
recycled id is never safe to kill.

Commands run in order, each as the leader of its own process group, with output on disk. The commands run with standard
input connected to the null device, so a command that reads it sees end of input at once. The first non-zero exit ends
the tier as a `fail`; a missing executable is a `fail` with the error in the log. The tier has one time bound. When it
passes, or the runner gets SIGINT or SIGTERM, the whole process group gets SIGTERM and, up to 10 seconds later, SIGKILL,
and the attempt is recorded `aborted` with `timeout` or `interrupted`. Any other exception stops the group the same way
and is recorded `aborted` with `crashed`, then raised again.

## Changes made while a tier runs

After the commands finish the runner computes the worktree tree again. If it differs, the attempt is recorded `aborted`
with `abort_reason: state_changed` and the first 20 paths that differ in `drift_paths`, keeps the real `exit_code`, and is
never reusable. This catches a command that writes into the repository (a gate that creates a file or rewrites a
tracked one, such as a lock file) and another process that changes the shared checkout during the run. The command
prints the paths and the hint to ignore them or declare `verification.exclude`.

## The command and its marker

[`run-verification`](cli-reference.md#run-verification) prints what it found, then the tail of the log; the output and
the exit codes are described there.

For every result it returns (ran, cached, shared or aborted) the command appends one line to the unit's comments:

```
[VERIFICATION_RUN] key=<12 hex> tier=<tier> result=<result> duration=<seconds>s cached=<true|false> waited=<seconds>s
```

The key is not the unit's, so this line is the only per-unit provenance of a record: the unit, the result and whether it
ran, was cached or was shared. It holds no log text. It is appended under the backlog lock. The three commands an agent
uses to add a comment (`log-tdd`, `log-comment` and `log-verdict`) reject text that contains the tag. Other commands that
take free text do not check for it yet. The marker is a convenience for a reader of the unit file; the record is the
evidence. No flag takes a result, a key, a duration or marker text; the only flags are `--tier` and `--no-cache`. When the
append fails the command exits 1 and says that the record exists.

## Audit evidence, not tamper-proof

<!-- canonical-sentences:start -->
A record is audit evidence, not tamper-proof. Agents run as the same operating-system user as devbench, and the SDK
session runs under `bypassPermissions`, so a record is a file that an agent could write. A hook can cover the Write and
Edit tools by name and the Bash tool by pattern, and nothing else; guards fail open and have operator overrides. The
declared command list lives in `backlog/config/`, which `guard-work-unit-write.sh` allows agents to write, so an agent can
edit the list, change its hash and obtain a fresh pass record. A `pass` record proves that the command list of that
moment exited 0 on the code state its key names. The configuration is a file an agent can edit. `commands`,
`key_files` and `exclude` are in the key, so an edit makes a new key and needs a fresh run; the record that run writes
can then serve later states it did not test: `exclude: ['**']` leaves every untracked file and every unstaged edit out
of the key, and a shorter `commands` list proves less. A `pass` record also does not prove that the suite is meaningful,
hermetic or deterministic.
<!-- canonical-sentences:end -->

Other places carry only the first sentence, shortened to a clause, where the text is read at the point of use.

## Limits

- **Non-hermetic suites.** The key covers the code state, the commands and the key files. It does not cover anything
  outside the repository, such as a service the suite calls, the clock or the network, so a cached `pass` can differ from
  a fresh run of a suite that depends on them; `--no-cache` runs it again. The record says what happened once; it cannot
  make the suite deterministic.
- **Submodules.** A dirty submodule working tree changes nothing in the worktree tree, because git records only the
  submodule's commit.
- **Ignored files.** An ignored file is not in the state. List one that matters in `key_files`.
- **A change that ends equal.** A command that edits a file and puts it back, or a stash that is pushed and popped,
  leaves the same tree and is not detected. A caller should not start a run before the RED gate of a unit; this phase
  does not enforce that.
- **Loose objects.** Computing a state writes trees and the blobs of modified and untracked files to the repository's
  object store ([details](#code-state-and-key)), so a large untracked file that is not ignored costs its size again each
  time its content changes.
- **Output and commands.** A log holds the commands' output as printed, unredacted, and a record holds each command
  string. Keep secrets out of commands and out of what the suite prints. A key directory is created with mode `0700` and
  a log with mode `0600`.
- **Files in a records directory.** devbench opens the records, the marker and the logs of a key as the user that runs
  it, and does not check what kind of file each name is. A link or a pipe put in the place of a log or a record makes a
  call print the end of another file, or wait, and a log that is gone makes it fail with a traceback. None of these can
  produce a pass, and they are files an agent could write, like the records themselves.
- **Platform.** POSIX hosts only (file locks and process groups). Exercised on Linux only; the lowest git version that
  works is not established.
- **Unbounded growth.** Records and logs are never pruned by devbench.
