# Verification: run each gate once per code state

`devbench run-verification <unit-id> --tier fast|full [--no-cache]` runs a declared tier of commands once for the exact
code state of a unit's repository and keeps the outcome as a record. Asked again for the same state, by the same unit or
another, it reads the record instead of running the commands. Callers that ask at the same moment share one run.

The feature is off by default. With the `verification:` section absent, or `enabled: false`, no command runs and no file
is written. With the feature off, six things differ: `run-verification` and `verification-runs` are listed; `log-tdd`,
`log-comment` and `log-verdict` refuse text that contains `[VERIFICATION_RUN]`; `config-resolve` accepts `verification`
and lists it among the valid fields; `run-tests` with more than one argument, which used to end in an uncaught error, now runs the tests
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
- [The fast tier](#the-fast-tier)
- [Before every commit](#before-every-commit)
- [Figures and the listing](#figures-and-the-listing)
- [The canary](#the-canary)
- [Audit evidence, not tamper-proof](#audit-evidence-not-tamper-proof)
- [Safeguards](#safeguards)
- [Limits](#limits)
- [Migration](#migration)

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

- `key_version`, which is 2; any change to this list raises it, so an old record never matches silently, and a record
  made under version 1 no longer matches and is not migrated;
- `repo`, the canonical `org/repo` name, and `tier`;
- the worktree tree;
- the commands that run, as the SHA-256 of the canonical JSON array of the command strings; their order counts. For a
  fast request these are the commands after [the policy and the substitution](#the-fast-tier), not the declared ones;
- `key_files`, each repository-relative path with the SHA-256 of its contents, or `null` when the file is absent, which
  differs from the digest of an empty file;
- the declared `exclude` globs, as the SHA-256 of the sorted list;
- only for a fast request whose selector ran: `select`, the SHA-256 of the declared selector text, and `selected`, the
  SHA-256 of the canonical JSON array of the lines it printed. Every other request has neither name, so the key of a
  full request is made of the names above and nothing else.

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
| `key_components` | `staged_tree`, `worktree_tree`, `commands_sha256`, `key_files` (path and digest) and `exclude_sha256`, so a reader can see why two runs did not share a key; a selected fast run adds `select_sha256` and `selected_sha256`, which no other record has. |
| `commands` | The commands as they ran: the declared ones; for a fast run, the ones the task-type policy kept, and for a selected fast run those with the selected lines in place of the placeholder. |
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

With the feature on for the unit's repository, `read-unit <id>` and `read-unit --strip-comments <id>` add a last key,
`verification`, so a reader sees at once whether a record exists and what a plain `run-tests` would do. The object is
advisory text for every caller of `read-unit`, not only for judges. It is one lookup of the key that a `run-tests <id>`
would use for the `full` tier, so it never reports a record of the fast tier: finding one would mean running the
selector, which a read does not do. It starts no verification command and no selector, writes no record, lock, marker
or log, and writes nothing to standard error. Computing the code state writes git objects, as a run does
([details](#code-state-and-key)), and every caller of `read-unit` pays for that. `read-unit` exits 0 whatever it finds:
a lookup that cannot finish says so in the object. With a fast tier declared, the plain form adds one more key after
this one ([`guidance`](#the-fast-tier)).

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

## The fast tier

A repository may declare a `fast` tier beside the `full` one, for the feedback an executor wants while it works. Its
keys are described once, in [`verification:` of the yaml reference](devbench-yaml-reference.md#verification----run-each-gate-once-per-code-state);
the commands that use it are [`run-verification`](cli-reference.md#run-verification) and
[`run-tests`](cli-reference.md#run-tests), both with `--tier fast`. A fast pass is feedback only. It is a record of the
`fast` tier under its own key, which the lookup of [`read-unit`](#the-verification-object-of-read-unit), `run-tests`
without a tier, the check before a commit and `git-ops-finalize` never read as a record of the `full` tier, so the
`full` tier still runs once per code state, for the judges and for the commit.

With the feature off, or off for the repository, none of this applies: no selector starts, no changed path is listed and
the unit file is not read for the policy.

**What runs.** A request for the `fast` tier is resolved before anything runs, cheapest step first:

1. The policy keeps some of the declared fast commands (the table below). When none is kept, the request falls back.
2. A kept command that carries the placeholder `{selected}`, with no `select` declared to fill it, falls back.
3. The code state is computed once, and only when a step below needs it. A changed path that matches `escalate_paths`
   runs the `full` tier, and the selector does not start.
4. When a kept command carries the placeholder, the changed paths go to the selector and the lines it prints replace the
   placeholder.

The request that results is keyed and run, or answered by its record, as any request is. With neither `escalate_paths`
nor a kept command that carries the placeholder, no state is computed for the resolution, no path is listed and no
selector starts.

**Policy.** The unit's task type and the Changes Manifest of its file decide which fast commands may run. "Production
rows" are the Manifest rows that are production source, as the TDD gate classifies them. A `docs` or `chore` unit with
none has no use for a selection of tests, so the commands that take one are left out and the selector never runs. The
file is read only for a fast request, after the checks that the tier is declared and verification is enabled. An
unreadable file or Manifest counts as having production rows.

| Task type | Production rows | Fast commands that run | Selector |
|-----------|-----------------|------------------------|----------|
| `docs` | none | those without the placeholder | not run |
| `docs` | at least one | all | runs |
| `chore` | none | those without the placeholder | not run |
| `chore` | at least one | all | runs |
| `test-only`, `refactor`, `behavior-fix`, `feature` | any | all | runs |
| none declared, or not one of the six | any | as `behavior-fix` | runs |

**The placeholder.** `{selected}` is the one token that devbench knows inside a command. After the command is split by
shell quoting rules it must be a whole argument (a quoted `'{selected}'` is one), at most once in a command, and only in
a `fast` command; any other use is an error when the configuration loads, which names the key, and so is a `select` when
no `fast` command carries the placeholder. A command without it runs as declared. Each line the selector printed
replaces the placeholder as an argument of its own and the command is put back together with shell quoting, so a line is
never read as a shell command, a glob or a second argument. A line that starts with `-` is still an argument that the
command may read as an option: write `--` before the placeholder when the tool needs it.

**The selector.** `select` is one command, split by shell quoting rules and run without a shell, in the repository
checkout, with the environment of the caller and as the leader of its own process group. It reads on standard input the
changed paths, one per line, and prints one selector per line on standard output; standard error is discarded, so run
the selector by hand to see its errors. The paths are data and are not trusted: a selector must not echo one as an
option. Output is read as UTF-8, split on line feeds only; blank lines are dropped and every other line is kept as
printed. The selector has `select_timeout_seconds` to finish, and at most 65536 bytes of its output are read. On a
timeout, on output past that size and when the caller is interrupted, the whole process group is killed at once: a
selector only reads. Whether a selection is wide enough is the workspace's to get right: a selector that leaves out a
test the change affects is caught only by the `full` tier at the commit. For example, with a selector
`scripts/select-checks`, a fast command `scripts/run-checks -- {selected}` and the changed paths `src/a.py` and
`docs/b.md`, a selector that prints `checks/a` and `checks/b` makes the command
`scripts/run-checks -- checks/a checks/b`.

**The changed paths.** The paths that differ between `HEAD` and the worktree tree of the
[code state](#code-state-and-key), root-relative as `exclude` and `key_files` are: modified, added, untracked and
deleted paths, names with spaces included. `HEAD` is the base because the difference from it is cumulative: it covers
everything changed since the last commit, however many rounds it took. A path under `exclude` and devbench's own files
are not in the tree, so they are never listed and never escalate. A path that holds a line break cannot be sent one to a
line, so the request falls back. An empty list is not special: the selector gets empty input and its answer decides.

**Escalation.** `escalate_paths` are git pathspec globs relative to the repository root, with `**` as git reads it,
matched by one git call on the changed paths and never by a pattern match of devbench's own. The match is on changed
paths, not on the Changes Manifest. Any match runs the `full` tier for this request. It is not a failure, so it is not
logged.

**Falling back runs the full tier.** A fallback or an escalation does not run the fast commands. The request runs as the
`full` tier: the full commands, timeout, key and record directory, on the state that was computed. A decisive `full`
record of the same state answers it with no command, a run already in flight is shared, and `--no-cache` carries over.
The direction is one way: a `full` record may answer a `fast` request that falls back or escalates, and a `fast` record
never answers a `full` one. The cost is that a fast request that falls back or escalates waits as long as
`run-tests --tier full`, with the same wait bound. Every failure goes toward more verification and none can end in a
pass that no command earned.

**What the caller sees.** The block that `run-verification` prints for a fast request has, after `tier:`, which names the
tier that ran, `tier_requested: fast`, `reason: <reason>` and, for a fallback only, `fallback: <reason>`. A request for the
`full` tier prints none of them. The marker and the hint name the tier that ran. A fallback also writes one `WARNING` to
the orchestrator log, `[VERIFICATION_FALLBACK] unit=<unit-id> repo=<org/repo> reason=<reason>`, with those fields only and
never the output of the selector or the text of an error; an orchestrator log line is not evidence, because
`devbench log` can write any line. The reasons:

| Reason | When | Ran |
|--------|------|-----|
| `selected` | The selector ran and its lines replaced the placeholder. | `fast` |
| `unselected` | No kept command carries the placeholder, so the fast commands ran as declared. | `fast` |
| `escalation` | A changed path matched `escalate_paths`. | `full` |
| `selector_not_declared` | A kept command carries the placeholder and no `select` is declared. | `full` |
| `selector_start_failed` | The selector could not be started: a missing or not executable program. | `full` |
| `selector_failed` | The selector exited non-zero. | `full` |
| `selector_timeout` | The selector did not finish in `select_timeout_seconds`. | `full` |
| `selector_output_invalid` | The output is not UTF-8, is longer than 65536 bytes or holds a NUL character. | `full` |
| `selector_empty` | Nothing was left of the output after the blank lines were dropped. | `full` |
| `changed_paths_unavailable` | The changed paths could not be listed, or one holds a line break. | `full` |
| `no_applicable_commands` | The policy kept no command. | `full` |

**What the key holds.** The key of a fast request is made of the commands that run, so two task types that keep
different commands, two selector texts or two selections never share a record ([the key](#code-state-and-key)).

**What the executor is told.** The executor is told through the output of `read-unit`: no agent prompt, skill or hook file
carries this. With verification on for the repository and a `fast` tier declared for it, `read-unit <id>` (not the form
with `--strip-comments`) ends with a key `guidance`, a list of three fixed sentences. Only the canonical unit id is
filled in, and a reader can follow them or not:

1. `To iterate with fast feedback, run: uv run devbench run-verification <unit-id> --tier fast`
2. `A fast pass is feedback only: the full tier runs once per code state for review and for the commit, and the commit is refused without a passing full-tier record for its tree.`
3. `Do not run the declared full-tier commands directly: run-tests and run-verification run them once per code state and share the result. Single test runs that you record in the TDD log are not affected.`

## Before every commit

With verification enabled for a repository, `git-ops` and `git-ops-finalize` check the tree they are about to commit.
The check runs in the two commit methods of `GitOpsService`, `commit_and_push` and `commit_local`, after the files are
staged and before the staged secret scan, the commit and any push. It ensures a record and then decides:

1. The staged tree must equal the worktree tree, computed as [the key computes it](#code-state-and-key). A difference
   means that some paths are modified but not staged, or are untracked and not ignored, so a record of the worktree tree
   would not describe the commit. The check refuses, names the first 20 paths that differ and runs nothing.
2. The `full` tier must have a passing record for that tree. A decisive `pass` is used as it is, which is the record a
   judge's `run-tests` of the same tree wrote. A decisive `fail` refuses without a run. With nothing decisive the tier
   runs once, shared with any caller that is already running it, and the outcome decides
   ([how long a caller waits](cli-reference.md#run-verification)).

With `canary_every_n_units` set, one check in N runs the full tier again before it decides; see
[The canary](#the-canary).

At `git-ops-finalize` the check also runs when nothing is left to commit, on the head that the push would upload. It is
a record hit when every unit was checked at its commit, and otherwise one run of the tier before the push.

The check trusts the record store as every reader of a record does: a record forged well-formed is accepted
([Audit evidence, not tamper-proof](#audit-evidence-not-tamper-proof)).

With the feature off for the repository, the check returns before any git command, and nothing changes.

A refusal ends the command with exit 1 and nothing is committed or pushed. The command logs the refusal, prints it to
standard error and appends it to the unit's comments as one audit line, which the orchestrator reads as a hard failure of
the step (exit 1 of `git-ops`, see [`cli-reference.md`](cli-reference.md#git-ops)), so a refusal blocks the unit for an
operator. `git-ops-finalize` has no unit, so its line goes to the most recent unit that is in review or done. The line
is the tag `[VERIFICATION_REFUSED]`, the phrase of the reason, the facts that apply and, where there is one, a hint:

```
[VERIFICATION_REFUSED] <phrase>: key=<12 hex> result=<result> abort_reason=<reason> log=<log> paths=[<json list>]. hint: <hint>
```

The phrases and the text of the hint are fixed. A path is written as JSON, and nothing a record or another error
quotes is copied into the line; the log of the orchestrator, which the command also writes to standard error, holds the
exception text of a `request`, `state` or `record` refusal, as one escaped line. The eight reasons:

| Reason | Phrase | When |
|--------|--------|------|
| `request` | verification could not be set up for this repository | The request could not be made: the `full` tier is not declared, or the checkout could not be resolved. |
| `state` | the code state could not be computed | git failed, the index has unmerged paths, or a key file is not a regular file or cannot be read. |
| `record` | a record of this code state could not be read | The records directory holds a record, a marker or a log that devbench cannot read ([details](#records)), or the record of the key is labelled with a tier other than `full`, which a run of devbench never writes there. |
| `unstaged` | the staged tree is not the tree that was verified: these paths differ | The staged tree is not the worktree tree: a unit commit stages only the paths of its Changes Manifest, so the paths are outside it. The hint is to remove the paths, ignore them in a local exclude file or declare `verification.exclude`. |
| `moved` | the code state changed while the record was being made | The key of the outcome is not the key of the tree that was checked. |
| `failed` | the full tier failed for this tree | The decisive record is a `fail`. The hint says how to run it again. |
| `aborted` | the run of the full tier for this tree was aborted | The attempt ended `aborted`, for one of the reasons in [the records table](#records). |
| `running` | another run of the full tier for this tree had not finished when the wait ended | Another caller's run of the key was still going when the wait ended; call again to wait for it. |

A `failed` or `aborted` refusal names the key, the result and the log of the record, and its hint is the command that
runs the tier again: `run-verification <unit-id> --tier full --no-cache`. An `aborted` record of `state_changed` gets
the hint to ignore the files or declare `verification.exclude`, because a command of the tier wrote into the repository.
A run artifact that the tier leaves in the checkout is drift of that kind, and the remedy is to ignore it or exclude
it. A SIGTERM or SIGINT that reaches the command while the tier runs for it stops the whole process group and is
recorded `aborted` with `interrupted`, so the command refuses with the `aborted` reason; it does not end with a
traceback. A log is unredacted, as [the limits](#limits) say. How a refusal is read and cleared is in
[the FAQ](faq.md#my-task-blocked-at-git-ops-with-verification_refused----what-do-i-do).

The key is the key that `run-tests` uses for the `full` tier, so a commit costs no run when the staged tree is the tree
a judge read and `commands`, `key_files` and `exclude` have not changed since. It costs one run when they did, or when
the tree differs. A pass of the `fast` tier for the same tree is under another key and does not count: the commit runs
the `full` tier once and leaves the fast record alone. A fix round after the judges makes a new tree, and each of these
makes a new key: an executor retry, the inline orphan cleanup, a tool that rewrites files, and a raise of `key_version`.
Because [the key](#code-state-and-key) keeps the staged version of a tracked path under an `exclude` glob, staging an
edit of a tracked path under an `exclude` glob changes the key, so the commit costs one fresh run. An untracked file or
an unstaged edit under a glob is left out of both trees, so it is no difference, and no record proves anything about it.

Every request of the check carries the unit label `git-ops`, for both commands, so the `unit_id` of the record and the unit of
its `running.json` is `git-ops`, not the id of the unit that is committing. The check prints nothing and writes no
`[VERIFICATION_RUN]` marker: the record, and the log of a run it started, are what it leaves, and a refusal is the one
line above. It installs a handler for SIGINT and SIGTERM around the record step only, and only in the main thread.

The two methods are not the only places that commit. Three commits do not go through them: the orphan cleanup chore
commit, the fixup commit and the autosquash of the secret fold, and the commit of the parent submodule pointer. In
deferred mode the check of the branch head at `git-ops-finalize` covers them; in standard mode the next
`commit_and_push` of the unit checks the tree that results. What each mode does around the check is in
[`git-ops-modes.md`](git-ops-modes.md#verification-before-every-commit).

## Figures and the listing

With verification enabled for a repository, `report` shows what the records and the markers hold, and
[`verification-runs`](cli-reference.md#verification-runs) lists them. With the feature off for every repository none of
this exists: `report` reads no record and no unit file for it, and `verification-runs` refuses with exit 1.

Two sources feed every figure, and both are read on each call and kept nowhere else:

- **Records.** A record names its unit in `unit_id` ([Records](#records)). The runs of a unit are its records of the
  `full` tier, aborted attempts included, because each is one attempt. Its suite wait counts the duration of every
  record of the unit, in any tier.
- **Valid markers.** A marker is a line of the unit's `## Comments` section, read only after the line `## Comments`, that
  matches [the marker template](#the-command-and-its-marker) in full from the start of the line, with the author
  `agent/orchestrator`, finite numbers and a time that parses, and whose 12-digit key is the prefix of exactly one key
  directory that holds a record of the marker's tier. Any other line is not counted and raises nothing. A cache hit is
  a valid marker of the `full` tier with `cached=true`; an answer is any valid marker of the `full` tier; the minutes
  saved are the durations of the cache hits; the suite wait adds the `waited` of every valid marker, in any tier.

Read the figures as bounds, not totals. The hit rate and the minutes saved are lower bounds: the check before a commit
that finds a record leaves no marker, and a record that is removed takes its markers out of the count. Suite wait is
consumer-seconds: callers that wait for the same run at the same moment each count in full. A marker is a convenience,
not evidence ([the marker](#the-command-and-its-marker)). The figures are as complete as the records and markers that
exist. A forged record or marker inflates them, as [Audit evidence, not tamper-proof](#audit-evidence-not-tamper-proof)
says of every record.

`report` adds three things, each only when it has something to say, and none of them when verification is enabled for no
repository. The totals row follows the existing rows under the banner line, and the warning row follows it:

```
Verification              full-tier runs 12, cache hits 31 of 43 (72%), minutes saved 184.5, disagreements 1
Suite wait over limit     E1-F1-S1-T2 62.5% of 40.0 min (limit 50%); E1-F2-S1-T1 80.0% of 12.5 min (limit 50%)

Verification by unit (active units):
  - E1-F1-S1-T2: full-tier runs 3, cache hits 5 of 8 (62%), suite wait 25.0 min, saved 12.5 min
  - git-ops (commit checks): full-tier runs 2
```

- **The totals row** is shown when there is a run, an answer, a disagreement or an unreadable key directory. It counts
  every unit that the report shows, finished units included, after `--include`, `--exclude` and `--session`. The rate in
  brackets is the share of the answers that were cache hits, rounded to the nearest whole percent (a tie goes to the
  even number: 5 of 8 is 62%), and is left out when nothing was answered.
  `, unreadable key directories <n>` ends the row when a key directory could not be read, and is left out otherwise. The
  disagreements are counted per key that holds a record of a shown unit or, in a report with no filter, of the commit
  check.
- **The warning row** is shown only with `suite_wait_warning_share` set, and lists the active units (in progress, in
  review, blocked or on hold) whose suite wait is over the share, in index order.
- **The panel** lists the active units that have a record or a valid marker, in index order, then the `git-ops` line (the
  `full`-tier records of the check before a commit) in a report with no filter when it has a run. It follows the
  Declined listing and comes before the closing line, and a report with `--since` leaves it out.

The stored snapshot is not changed: its rows come from files outside its freshness key, so a snapshot served while the
orchestrator log is unchanged can lag a new record until the log advances.

**The listing.** `verification-runs [--repo <org/repo>] [--unit <id>]` prints one line per record and one per valid
cached marker, oldest first by the UTC minute, records before cached answers inside a minute, then by key, sequence and
unit:

```
2026-12-29T10:05Z ran tier=full result=pass key=7f3a7f3a7f3a seq=0001 duration=412.8s abort_reason=- disagreement=false unit="E1-F1-S1-T2" repo="org/repo"
2026-12-29T10:31Z cached tier=full result=pass key=7f3a7f3a7f3a seq=- duration=412.8s abort_reason=- disagreement=- unit="E1-F1-S1-T3" repo="org/repo"
```

The provenance is `ran` for a record that passed or failed, `aborted` for an aborted record, and `cached` for a valid
marker with `cached=true`, which names the unit of the file that holds it and takes its repository and tier from the
records of the key it names. A cached answer writes no record, so it has no sequence. `disagreement=true` marks a record
that disagrees ([The canary](#the-canary)). A line holds fixed fields only: `unit` and `repo` are free text in a record,
so they are printed as JSON strings, and no command and no log text is printed. `--repo` and `--unit` keep the lines
whose field equals the value exactly, and the unit is not looked up, so `--unit git-ops` lists the records of the check
before a commit. Only the directories of the records directory that are named by 64 lower-case hex digits are key
directories; `canary.json`, `canary.lock`, a stray file and a link are never listed. A key directory that cannot be read
is skipped and counted on standard error as `warning: <n> key directories could not be read`, and the exit code stays 0.
The exit codes are in [the entry of the command](cli-reference.md#verification-runs).

**The budget.** With `suite_wait_warning_share` set
([the key](devbench-yaml-reference.md#verification----run-each-gate-once-per-code-state)), a unit is over the share when
its suite wait is strictly more than the share times its elapsed time. The elapsed time runs from the unit's first
claim, not its latest, to now: a unit that was claimed again keeps the start of its first attempt, which can only make the warning rarer, and a
warning that is missed costs less than one that is false. A unit with no claim, or whose elapsed time is not above 0,
gets no warning. `report` lists the active units that are over. `run-verification` prints one line before the log tail,
after any hint, when its own unit is over, and counts the wait of this call, whose marker is appended after the block is
printed. It prints nothing when the run is still going (exit 4), and when it cannot read what the numbers need it logs
one warning line and prints nothing. `run-tests` and `read-unit` never print it.

## The canary

With `canary_every_n_units` set ([the key](devbench-yaml-reference.md#verification----run-each-gate-once-per-code-state)),
one look in N of [the check before a commit](#before-every-commit) runs the full tier again for a tree that already has
a passing record, and decides on the result. The look is the canary's turn.

The counter is one for the workspace, shared by every repository that has verification on. It counts the code states
that the check looks at: a look at a state other than the last one it looked at is one more unit, and a look at the
same state again (a retried commit, or `git-ops-finalize` on the tree of the last unit) changes nothing. A unit is one
code state in the usual flow, and a fix round after a refusal adds one. The check takes the turn after it has found the
staged tree equal to the worktree tree and before it ensures the record, so a refusal for an unstaged path never
reaches it. The rule, under a lock:

| Case | The look | Result | Counter |
|------|----------|--------|---------|
| a | is at the state of the last look | ordinary | unchanged |
| b | is at a new state, and the count with it is below N | ordinary | count + 1 |
| c | is at a new state, the count with it is at least N, and the state has a passing record | the turn: the full tier runs again | 0, written before the run |
| d | is at a new state, the count with it is at least N, and the state has no passing record | ordinary | count + 1 |
| e | finds the counter file unreadable or invalid, or the lock path or the temporary path (`canary.json.tmp`) neither absent nor a regular file | ordinary, with a note | unchanged |
| f | finds the lock not free within 10 seconds | ordinary, with a note | unchanged |

The turn is used up at the first attempt, so a retry never repeats a long suite. With N = 1 every state is forced. With
no passing record (case d) the count stays at or above N, so the next state is due again.

The forced run is the `full` tier run again, as `--no-cache` runs it, shared with a run of the same state that is
already going. The record it writes carries the label `git-ops` and the usual fields. It has three outcomes:

- **Pass.** The commit goes on. The record of the run joins the history of the key.
- **Fail.** The check refuses with the reason `failed` ([the table](#before-every-commit)) and logs one warning,
  `[VERIFICATION_CANARY_DEFECT] key=<12 hex> earlier_sequence=<n> sequence=<n>`, with fixed fields only. A later
  `--no-cache` pass lets the commit through, and the history keeps the disagreement.
- **Aborted, or no record when the wait ended.** The earlier passing record stays in force and the commit goes on. The
  check logs one warning, `[VERIFICATION_CANARY_NOTE] key=<12 hex> reason=aborted` or `reason=running`. A termination
  signal still ends the command with nothing committed, and the retry finds the earlier pass.

A **disagreement** is the `fail` after a `pass` on the same key that [What a result means](#what-a-result-means)
describes, made exact: a record with the result `fail` whose sequence is higher than that of some record with the result
`pass` in the same [key](#code-state-and-key). An aborted record is never one side of it. It is computed from the
records alone, so a judge's `--no-cache` run and a forced run count alike. It is reported in the log by the defect
line, in `report` as the disagreements of the totals row, and in the listing as `disagreement=true` on the record that
disagrees. The newest decisive record still decides a caller, so after a disagreeing `fail` callers see a fail until
someone runs `--no-cache` again.

The counter is `canary.json` in the records directory, `{"version": 1, "units_since_canary": <n>, "last_key": <64 hex or
null>}`, and the lock is `canary.lock` beside it; the state is written through `canary.json.tmp`, which exists for a
moment. Neither file is created while the key is absent or the feature is off. The counter is read as a record is read
by the bulk readers, and an unreadable counter, an unusable lock or temporary path or a lock that is not free within the
bound never blocks or refuses a commit: the canary is skipped, one warning `[VERIFICATION_CANARY_NOTE] key=<12 hex>
reason=counter_unreadable` or `reason=counter_locked` is logged, and devbench does not rewrite a file it cannot read.
The operator removes it.

The canary never refuses a commit whose decisive record is a pass unless the forced run decided `fail`. It never
repeats a forced suite on a retry, writes no marker, no unit comment and no output of its own, and adds no field to a
record. It can notice a suite that disagrees with itself at the one state in N that it forces. It cannot notice a result
that is wrong the same way twice, and a pass does not prove the suite meaningful, hermetic or deterministic.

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

## Safeguards

This section indexes the safeguards of the feature. Each is stated once, in the section that the table links; the three
after the table are stated here because no other section says them.

| Safeguard | What it guarantees, and where it is stated |
|-----------|---------------------------------------------|
| A failure is never a pass | Only a `pass` lets a commit through; a `fail` is served as evidence and refuses it, and an `aborted` run is never decisive. [What a result means](#what-a-result-means), [One run per key, and recovery](#one-run-per-key-and-recovery) |
| Single flight | Callers for one key share one run; callers for different keys never wait for each other. [One run per key, and recovery](#one-run-per-key-and-recovery) |
| A disturbed run is not trusted | A change to the code state while a tier runs makes the run `aborted`. [Changes made while a tier runs](#changes-made-while-a-tier-runs) |
| The full tier at every commit | Every unit commit and the check at finalize need a passing `full` record for their tree. [Before every commit](#before-every-commit) |
| No hidden flakiness | Every run writes a new record, the first failure stays in the trail, and a `fail` is served, not re-run by every caller. [What a result means](#what-a-result-means) |
| Judge independence | A judge can force a fresh run with `--no-cache`. [How judges read a record](#how-judges-read-a-record) |
| Environment variance | The key holds the code state, the commands and the key files; nothing outside the repository is covered. [Code state and key](#code-state-and-key), [Limits](#limits) |
| The canary | Every Nth code state is verified again; a disagreement is a defect of the mechanism. [The canary](#the-canary) |
| The write guard | A hook refuses agent writes to the records; a record is audit evidence, not tamper-proof. [The write guard](#the-write-guard), [Audit evidence, not tamper-proof](#audit-evidence-not-tamper-proof) |

- **No time-based reuse.** A record has no expiry and the key holds no time, so a record is served for as long as the
  code state, the commands, the key files and the `exclude` list stay the same, and never because it is recent. A
  caller who doubts a record runs the tier again with `--no-cache`.
- **One key per repository.** The key holds the `org/repo` name and a unit has one target repository, so every key of
  a unit carries the same `org/repo`, and units in different repositories never share a record.
- **One switch.** `enabled: false`, or no `verification:` section, turns the whole feature off. No key turns reuse off
  alone, and `--no-cache` runs one call again without changing any setting.

## Limits

- **Non-hermetic suites.** The key covers the code state, the commands and the key files. It does not cover anything
  outside the repository, such as a service the suite calls, the clock or the network, so a cached `pass` can differ from
  a fresh run of a suite that depends on them; `--no-cache` runs it again. The record says what happened once; it cannot
  make the suite deterministic.
- **Submodules.** A dirty submodule working tree changes nothing in the worktree tree, because git records only the
  submodule's commit.
- **Ignored files.** An ignored file is not in the state. List one that matters in `key_files`.
- **A change that ends equal.** A command that edits a file and puts it back, or a stash that is pushed and popped,
  leaves the same tree and is not detected. A caller should not start a run before the RED gate of a unit; devbench
  does not enforce that.
- **Loose objects.** Computing a state writes trees and the blobs of modified and untracked files to the repository's
  object store ([details](#code-state-and-key)), so a large untracked file that is not ignored costs its size again each
  time its content changes.
- **Output and commands.** A log holds the commands' output as printed, unredacted, and a record holds each command
  string. Keep secrets out of commands and out of what the suite prints. A key directory is created with mode `0700` and
  a log with mode `0600`.
- **Files in a records directory.** devbench opens the records, the marker and the logs of a key as the user that runs
  it, and does not check what kind of file each name is. A link or a pipe put in the place of a log or a record makes a
  call print the end of another file, or wait (`read-unit` can wait, because it reads the records), and
  a log that is gone makes it fail with a traceback. None of these can produce a pass, and they are files an agent could
  write, like the records themselves.
- **Platform.** POSIX hosts only (file locks and process groups). Exercised on Linux only; the lowest git version that
  works is not established.
- **Unbounded growth.** Records and logs are never pruned by devbench.
- **Shared checkout.** The worktree tree holds every unit's edits in a checkout that more than one unit uses. While
  another unit's edits are modified but not staged, this unit's commit is refused with the `unstaged` reason and the
  paths, because the tree that would be committed is not the tree that was verified. The remedies are to wait for that
  unit, or to declare `verification.exclude` for output that is not code.
- **Order of the checks.** The check runs before the staged secret scan, so the full tier runs on staged content that
  the scan has not seen. A secret finding there makes a new tree, a new key and one more run, after the executor
  removes the secret.
- **A hook that changes the index.** A `pre-commit` hook that restages or rewrites files changes the tree after the check
  has verified it, and the commit is then a tree that no record covers. The check does not run hooks and cannot see them.
- **A command of the tier that changes the index.** The check compares the staged tree with the worktree tree once,
  before the record is ensured, and the key holds the worktree tree, not the staged tree. A command of the tier that
  unstages a path afterwards (for example `git rm --cached` of a file that stays on disk) changes neither the worktree
  tree nor the key, so the record stays a `pass` and the commit that follows can hold a staged tree that no record
  covers. The check does not take the staged tree again.
- **Reading every record.** `report`, `verification-runs` and the warning of `run-verification` read every key directory
  of the records directory on each call; `report` and `verification-runs` also read every unit file they show, and the
  warning reads the unit's own file, so the cost grows with the records and the units ([Figures and the
  listing](#figures-and-the-listing)). `write-snapshot` renders the report once per orchestrator iteration and pays it
  each time. Each record file is opened once, without blocking and without following a link, must be a regular file, and
  is read up to 1048576 bytes; a key directory that holds a file that fails any of this, or that is not a valid record
  (text that is not JSON, JSON nested too deep to read, a time or a number out of range), is skipped and counted, never
  printed. The readers of one key (`read-unit`, `run-tests`, the check before a commit) are as the bullet on files in a
  records directory says.
- **The counter file.** `canary.json` is the one file that devbench rewrites in the records directory. It is the same
  class as the bullet on files in a records directory, softened by the bounded read and by a check of the lock path and
  the temporary path (`canary.json.tmp`) before the lock is opened: an agent can write it, a pipe or a link in its place
  is refused, and a counter that cannot be read stops the canary, not a commit ([The canary](#the-canary)).
- **A forced run inside a commit.** When the canary's turn comes, the check runs the full tier again inside the
  `git-ops` call, so that call lasts as long as the tier does, and the time bound of the tier applies. It is one in N.

## Migration

The feature is off by default and changes no backlog file format, so migrating is a matter of operating the switch.
Each row is one event; the section it links states the facts.

| Event | What happens | Stated in |
|-------|--------------|-----------|
| Turning it on | Set `enabled: true` and declare a `full` tier at the project level or in the override of each repository that has it on. A repository that has it on and no `full` tier makes the loader refuse the file and name `verification.tiers.full`. | [Configuration](#configuration) |
| Units already in flight | No unit file needs an edit. The first call that needs the `full` tier of a code state runs it once, and every later call for that state is served the record. A unit reviewed before the switch has no record, so its `git-ops` runs the tier once, and `git-ops-finalize` runs it once when the head tree has no passing record. | [Before every commit](#before-every-commit) |
| A shared checkout | While another unit's edits are modified but not staged, a commit is refused with the reason `unstaged`; declare `exclude` for output that is not code. | [Limits](#limits) |
| A release that changes the key | A record made under an older `key_version` never matches and is not migrated. | [Code state and key](#code-state-and-key) |
| A release that changes the record layout | A record whose `record_version` is not the one the reader expects is refused, naming the file and the field; the operator fixes or removes the file outside an agent session. | [Records](#records) |
| Turning it off again | Set `enabled: false` or remove the section. No command runs and no file is written; the records, the logs and `canary.json` stay, `report` and `verification-runs` read nothing, and the guard hook stays registered. | [Before every commit](#before-every-commit), [Figures and the listing](#figures-and-the-listing), [The write guard](#the-write-guard) |
| Turning it on again | A record of a code state that has not changed, with the same commands, key files and `exclude` list, is served again. | [Safeguards](#safeguards) |
| A release that does not know the section | The schema rejects unknown keys at the top level, so a release without the section refuses a file that has it; remove the section before using such a release. | [Configuration](#configuration) |

**Enabling it.** In order:

1. Declare the `full` tier, and any `key_files` and `exclude`, as [the yaml reference](devbench-yaml-reference.md#verification----run-each-gate-once-per-code-state) says, or let the `configure-devbench` skill ask ([the quickstart](skills/configure-devbench.md)).
2. Run `devbench run-verification <unit-id> --tier full` for a unit of the repository. The first call runs the tier and writes a record; a second call for the same code state prints `cached: true` and runs nothing.
3. From then on `run-tests` serves that record to judges and the check before a commit requires it ([how judges read a record](#how-judges-read-a-record), [before every commit](#before-every-commit)).
