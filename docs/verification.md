# Verification: run each gate once per code state

`devbench run-verification <unit-id> --tier fast|full [--no-cache]` runs a declared tier of commands once for the exact
code state of a unit's repository and keeps the outcome as a record. Asked again for the same state, by the same unit or
another, it reads the record instead of running the commands. Callers that ask at the same moment share one run.

The feature is off by default. With the `verification:` section absent, or `enabled: false`, no command runs and no file
is written. With the feature off, six things differ: `run-verification` is listed; `log-tdd`, `log-comment` and
`log-verdict` refuse text that contains `[VERIFICATION_RUN]`; `config-resolve` accepts `verification` and lists it among
the valid fields; `run-tests` with more than one argument, which used to end in an uncaught error, now runs the tests
(`--tier` and `--no-cache` are accepted and ignored) or exits 2 with a usage line, and `run-tests` with a single flag
(an argument that starts with `-` and is longer than one character, such as `-x` or `--no-cache`), which used to exit 1
as an unknown unit, now exits 2 with a usage line, except `-h` and `--help`, which print the help (the next item);
`run-tests --help` lists those flags; and the hook `guard-verification-evidence.sh` is registered and refuses writes to
`.devbench/verification-records/`, because a script cannot read the configuration. Everything else is unchanged.

- [Configuration](#configuration)
- [Code state and key](#code-state-and-key)
- [Records](#records)
- [What a result means](#what-a-result-means)
- [One run per key, and recovery](#one-run-per-key-and-recovery)
- [Changes made while a tier runs](#changes-made-while-a-tier-runs)
- [The command and its marker](#the-command-and-its-marker)
- [How judges read a record](#how-judges-read-a-record)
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
name is not that of a record. A `running.json` is checked the same way. To clear such a refusal, the named file is fixed
or removed by the operator in a terminal outside the agent session; [the guard](#the-write-guard) refuses it inside one.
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

## How judges read a record

A judge does not run the suite itself. With the feature on for the unit's repository,
[`run-tests`](cli-reference.md#run-tests) is the reader: it serves the `full` tier record of the exact code state, and
starts the one shared run when there is none. It never runs `make test` or bare `pytest` in that case. With the feature
off, or for a repository that is not enabled, `run-tests` runs the tests as before and accepts `--tier` and `--no-cache`
only to ignore them.

- **What a call prints.** The block, the log tail and the exit codes are those of
  [`run-verification`](cli-reference.md#run-verification); only the hint names `run-tests`. `--tier` defaults to `full`.
- **The wait.** `run-tests` waits for the tier to end or for the wait bound that `run-verification` states, and then
  reports that the run is still going. A suite that takes 30 minutes holds the agent's call for up to 30 minutes, so
  the cost of a slow suite falls on the agent that reads it.
- **A fresh run.** `--no-cache` runs the tier again, shared with a run that is already in flight; without it a `pass` or
  a `fail` of this code state is served as it is.
- **The marker.** Every result a call returns appends one [marker](#the-command-and-its-marker) (not an exit 4 and not
  a refusal); the executor sees it on its next `read-unit <id>`, so two judges that read one record leave two markers
  with the same key.

### The `verification` object of `read-unit`

With the feature on for the unit's repository, `read-unit --strip-comments <id>` adds a last key, `verification`, so a
reader sees at once whether a record exists and what a plain `run-tests` would do. The plain `read-unit <id>` has no
such key. The object is advisory text for every caller of the flag, not only for judges. It is one lookup of the key
that a `run-tests <id>` would use for the `full` tier. It starts no verification command, writes no record, lock,
marker or log, and writes nothing to standard error. Computing the code state writes git objects, as a run does
([details](#code-state-and-key)), and every caller of the flag pays for that. `read-unit` exits 0 whatever it finds: a
lookup that cannot finish says so in the object.

| Key | Meaning |
| --- | --- |
| `tier` | `full`. |
| `status` | `pass` or `fail` when a record decided (the newest one); else `running` when a run holds the lock of the key; else `aborted` when only aborted records exist; else `none`. |
| `key` | The first 12 hex digits of the key, or null when the state could not be computed. |
| `cached` | true when a plain `run-tests` would serve the record (`pass` or `fail`), false when it would run or wait, null for `none`. |
| `duration_seconds` | The duration of the record, to one decimal; null for `running` and `none`. |
| `log` | The log of the record, relative to the workspace; null for `running` and `none`. |
| `request` | The command that serves it: `uv run devbench run-tests <unit-id>` with the unit's id. |
| `error` | Present only when the lookup could not finish, with `status` `none`: `the code state could not be computed` (and `key` is null) or `a record of this code state could not be read` (and `key` is set). Both are fixed phrases, never the text of a failure, which can quote what a record holds. |

A `running` status is read by trying the key's lock for sharing, without waiting and without creating it, and is not a
promise: the run can end a moment later.

### The write guard

The hook `guard-verification-evidence.sh` denies two kinds of tool call that target `.devbench/verification-records/`:

- the `Write` and `Edit` tools, when the path, once `..` segments are resolved, lies in that directory (compared
  without regard to case);
- the `Bash` tool, when the command is write-shaped: a `>`, `>>` or `>|` redirect to it, or one of these verbs with an
  argument that names it: `tee`, `rm`, `mv`, `cp`, `ln`, `install`, `touch`, `chmod`, `truncate`, `dd of=`, `sed -i`,
  `perl -i`. A backslash at the end of a line is removed with the line break, as the shell does, before the command is
  read.

A command that runs inside the directory is denied for any of those verbs, with any arguments, and for any redirect
except one to `/dev/null` and a duplication of a descriptor such as `2>&1`. It runs inside the directory when the
working directory the hook is given lies in it, or when the command has a `cd` or a `pushd` whose arguments name it, at
the start of the command or after `;`, `&`, a bar, a backtick or `(`. A later `cd` to another directory in the same
command does not undo that: the hook reads the text of the command, not the order its parts run in, so a command that
enters the directory and later writes elsewhere is denied. The operator works in a terminal outside the agent session.

A command longer than 65 536 characters that names the directory, or runs inside it, is denied unread, because the cost
of matching grows with the length of the command. A command that neither names the directory nor runs inside it is never
measured.

Reading stays allowed: `cat`, `tail`, `head`, `ls`, `grep` and `wc` on a log or a record are not write-shaped, so a
judge can open what it is told to. There is no override: no role and no variable lifts it. The hook is registered
whether the feature is on or off, because a script cannot read the configuration.

The guard reads the text of a command, not its intent, so it also denies a few commands that only read or only mention
the directory: `cp` with a file of the directory as its source, a commit message or a here-document with a line that
starts with one of the verbs and names the directory, a `>` or an arrow (`->`) in text before the directory name, and
`sed -i` on a file whose name contains the directory name. A file that only mentions the directory is changed with the
Edit or Write tool on that file, not with a command that names the directory. A corrupt record is repaired by the
operator in a terminal outside the agent session.

A command that writes through a wrapper or keyword before the verb (`sudo`, `env`, `command`, `exec`, `time`, `nice`,
`nohup`, a `NAME=value` assignment, `!`, `{`, `then`, `do`), a quoted or escaped verb, a string given to a shell
(`sh -c`, `eval`), `find -exec`, `find -delete`, `xargs`, an interpreter (`python -c`, `node -e`), `rsync`, a glob, a
name split by quotes or a backslash, a shell variable, or a command that does not contain the directory name
(`rm -r .devbench`, `mv .devbench ...`) is not recognised, and the `NotebookEdit` tool is not hooked. The guard stops a
slip, and what it leaves open is part of [what a record is not](#audit-evidence-not-tamper-proof).

## Audit evidence, not tamper-proof

<!-- canonical-sentences:start -->
A record is audit evidence, not tamper-proof. Agents run as the same operating-system user as devbench, and the SDK
session runs under `bypassPermissions`, so a record is a file that an agent could write. A hook can cover the Write and
Edit tools by name and the Bash tool by pattern, and nothing else; guards fail open, and some have operator overrides.
The declared command list lives in `backlog/config/`, which `guard-work-unit-write.sh` allows agents to write, so an
agent can edit the list, change its hash and obtain a fresh pass record. A `pass` record proves that the command list of
that moment exited 0 on the code state its key names. The configuration is a file an agent can edit. `commands`,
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
  call print the end of another file, or wait (`read-unit --strip-comments` can wait, because it reads the records), and
  a log that is gone makes it fail with a traceback. None of these can produce a pass, and they are files an agent could
  write, like the records themselves.
- **Platform.** POSIX hosts only (file locks and process groups). Exercised on Linux only; the lowest git version that
  works is not established.
- **Unbounded growth.** Records and logs are never pruned by devbench.
