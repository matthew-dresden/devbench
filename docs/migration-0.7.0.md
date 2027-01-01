# Migration: devbench 0.6.x -> 0.7.0

This page lists what you must do, and what you will notice, when you move from devbench 0.6.x to 0.7.0. Each item says
what changed, the setting that restores the old behavior where there is one, and where the full description lives. An
existing `devbench.yaml` loads unchanged: nothing is removed or rejected. Upgrade every machine that reads a
`devbench.yaml` before you write a new key in it, because an older devbench rejects a key it does not know.

## Before you upgrade

1. **gitleaks and git 2.44.** Every push now goes through a secret scan, so every machine that pushes needs gitleaks at
   the version devbench pins and git 2.44 or later. `make print-gitleaks-version` prints the pin and
   `make install-gitleaks` installs it for your user. `devbench check` and `devbench start` fail with install guidance
   when gitleaks is missing or is another version, and every push path refuses until that is fixed. With
   `git_ops.local_only` set to `true` nothing is pushed and none of this is checked. See
   [Install gitleaks](zero-to-ready.md#install-gitleaks),
   [Requirements and preflight](git-ops-modes.md#requirements-and-preflight) and
   [The runtime layer](secret-scanning.md#the-runtime-layer).
2. **Linux sandbox requirements.** On Linux the agent sandbox needs the `bubblewrap` and `socat` packages, Node.js and
   the one version of the sandbox runtime (`srt`) that devbench pins, and it needs unprivileged user namespaces to stay
   allowed: keep that setting permanently, after a reboot and in every VM and container that runs `devbench start`.
   `devbench check` and `devbench start` refuse to run on Linux until the packages, Node.js and the runtime are in
   place, and name what is missing. [Agent sandbox on Linux](zero-to-ready.md#agent-sandbox-on-linux) has the install
   commands, the setting and the checks.
3. **A GitHub token to start.** `devbench start` needs a GitHub token it can read, from a token file or the `GH_TOKEN`
   variable. A login that only the `gh` keyring knows does not count: the broker reads the token once at start, and
   agents never see it. With `git_ops.local_only` set to `true` no broker starts and no token is needed. See
   [GitHub token](cli-reference.md#github-token).

## What changes without any setting

4. **The branch is pushed after every commit.** In `defer_pr` mode devbench now pushes the shared branch after each
   work-unit commit, where 0.6.x kept it local until `git-ops-finalize`. A push that fails for one of the reasons the
   first section linked below lists (an unreachable or rejecting `origin`, a missing token, a timeout) is logged and
   reported but never blocks the unit, and the JSON line that `git-ops` prints for a deferred commit gains a `push`
   field; a secret found by the push is item 5. Set `git_ops.push_after_commit` to `false` to restore 0.6.x; to keep
   unpushed work off `origin` entirely, also set `git_ops.push_checkpoints` to `false` (item 6) and do not run
   `git-ops-finalize`. See [Branch pushes in deferred mode](git-ops-modes.md#branch-pushes-in-deferred-mode) and
   [Default semantics for new and changed keys](devbench-yaml-reference.md#default-semantics-for-new-and-changed-keys).
5. **Pushes and commits can be refused for a secret.** Staged files, the commits about to be pushed and every checkpoint
   are scanned. When the scan of staged files or of the commits about to be pushed finds a secret, `git-ops` exits `4`
   and the finding goes back to the executor; after three attempts the unit is blocked. Unpushed history that holds the
   secret is folded into clean commits where needed. There is no setting that turns the scan off for a push. See
   [Secret scan before every push](git-ops-modes.md#secret-scan-before-every-push) and
   [When a secret is found](git-ops-modes.md#when-a-secret-is-found).
6. **In-progress work is mirrored to origin.** devbench saves a unit's unfinished work, untracked files that
   `.gitignore` does not exclude included, as a ref named `refs/devbench/checkpoint/<unit id>`, and now copies that ref
   to `origin` through the broker. On a public repository anyone can read it, and the unpushed commits below it travel
   with it. Set `git_ops.push_checkpoints` to `false` to keep the refs local; `git_ops.local_only` keeps them local too.
   A ref that an earlier release wrote is never pushed retroactively; only a snapshot taken after the upgrade is
   mirrored. See [Checkpoint refs on origin](git-ops-modes.md#checkpoint-refs-on-origin) and
   [Exposure](git-ops-modes.md#exposure).
7. **More checkpoints.** A checkpoint is now also taken, for an in-progress unit with changed work, after each `log-tdd`
   entry for `RED`, `GREEN` and `REFACTOR` and when a quota wait begins, so after a hard crash the newest checkpoint
   that succeeded holds the work as of that moment. The local ref is written whatever `git_ops.push_checkpoints` says.
   Each phase entry waits for the snapshot and, when mirroring is on, for the mirror. A failure is only logged:
   `log-tdd` prints what it printed before and exits as before, and the quota wait goes on. See
   [Checkpoint refs on origin](git-ops-modes.md#checkpoint-refs-on-origin), [log-tdd](cli-reference.md#log-tdd) and
   [Work checkpoint at the start of a wait](quota-handling.md#work-checkpoint-at-the-start-of-a-wait).
8. **Finished and removed units delete their checkpoint ref.** With `git_ops.push_checkpoints` on, the ref of a Task
   that has a local checkpoint ref is deleted from `origin` when the Task becomes `done` or `declined`, and
   `devbench remove` deletes it whatever the unit's status. A delete that fails is logged with the command to run by
   hand. The local ref is never deleted. See [Checkpoint ref lifecycle](git-ops-modes.md#checkpoint-ref-lifecycle).
9. **Agents never push.** Under `devbench start`, agent sessions hold no GitHub credential, so they cannot push or run
   `gh` against GitHub; the limits that remain are listed under Who can push. A broker that `devbench start` runs
   performs every push, pull request merge and review reply, and the skills use `devbench merge-batch-pr` and
   `devbench pr-reply` in place of `gh pr merge` and `gh` replies. See
   [Agents never push](git-ops-modes.md#agents-never-push), [merge-batch-pr](cli-reference.md#merge-batch-pr) and
   [pr-reply](cli-reference.md#pr-reply).
10. **The agent sandbox.** Under `devbench start`, agent sessions run in an operating-system sandbox. A command that
    wrote outside the places the sandbox allows is now denied; list a directory in `agent_sandbox.allow_write` when an
    agent really needs it (some paths are always refused). See
    [agent_sandbox](devbench-yaml-reference.md#agent_sandbox----extra-writable-paths-for-agent-sessions).
11. **The credential sweep.** `devbench start` checks the places that Who can push lists for a GitHub credential an
    agent could read, the devbench checkout among them, and refuses to start while it finds one. The message names it
    and says how to move the token to a hidden location; if you use VS Code Dev Containers, turn off its git credential
    forwarding. With `git_ops.local_only` set to `true` the sweep does not run. See
    [Who can push](git-ops-modes.md#who-can-push).
12. **Sockets on Linux.** On Linux the agent sandbox hides the sockets in the temp directories it gives empty views of
    and the sockets that three environment variables name, `SSH_AUTH_SOCK` among them, and every `devbench start` proves
    with canary sockets before an agent runs that the private views hold and that the `SSH_AUTH_SOCK` socket cannot be
    reached, also under `git_ops.local_only`. `devbench start` refuses to run when a canary connects and when the proof
    cannot be carried out, and names which, so a start that passes needs no setting. See
    [Who can push](git-ops-modes.md#who-can-push) and [Agent sandbox on Linux](zero-to-ready.md#agent-sandbox-on-linux).
13. **Docker through a proxy.** Agent sessions no longer reach the Docker daemon directly. Their Docker commands go
    through a filtered proxy that `devbench start` runs, which refuses what would expose a credential or a path you did
    not allow. List the extra paths agents may mount in `agent_docker.allow_mounts`, and name the daemon with
    `agent_docker.daemon_socket` when devbench cannot find it; what happens when no Docker is available is described in
    the page below. See [agent_docker](devbench-yaml-reference.md#agent_docker----docker-for-agent-sessions) and
    [Docker for agents](zero-to-ready.md#docker-for-agents).

## New and optional

14. **Verification, off by default.** devbench can now run a project's own verification commands as a gate. It is off
    until you enable it: no command runs and no file is written before then, and the few differences that remain while
    it is off are listed at the top of its page. Its own page describes how to turn it on and what it changes; see
    [Migration](verification.md#migration).
