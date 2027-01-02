# Running the tests

`make validate` is the local gate: the lints, the format and type checks, the tests with the 98% floor, the workflow lint and the release tools tests, started together. CI also runs the secret scan, the lock check, CodeQL, the PR title check and the tests on the other Python versions. The tests inside the gate run in parallel (pytest-xdist), and the same suite can be split into shards that run in separate processes. This page is the one home for every setting that does that. The settings are Make variables, so `make test-unit TEST_WORKERS=4` and `export TEST_WORKERS=4` both work, except `SHARD`.

| Make variable | Default | What it does |
|---------------|---------|--------------|
| `TEST_WORKERS` | `auto` | The pytest-xdist workers of every test target: a number is exact, `0` is serial, `auto` is the CPUs this process may use (see [How the workers are chosen](#how-the-workers-are-chosen)). |
| `TEST_WORKERS_MAX` | `18` | The most workers `auto` starts. Empty lifts the cap. |
| `SHARD` | empty | `I/N` runs shard I of N of `make test-unit` or `make test-coverage` (see [Running one shard](#running-one-shard-and-all-of-them)). Only a value on the command line counts: an exported `SHARD` is ignored, and `make validate` and `make pre-push-check` stop with an error when given one. |
| `PYTEST_ARGS` | empty | Extra pytest arguments for every test target, such as `--shuffle-seed 11`. |
| `TEST_BUDGET_SECONDS` | `300` | The time the suite should take; a slower run warns (see [The time budget](#the-time-budget)). |
| `VALIDATE_JOBS` | `8` | How many prerequisites `make validate` runs at once (see [make validate](#make-validate)). |

`uv run pytest tests/...` without Make stays serial and has no time budget; the options `--shard`, `--shuffle-seed`, `--time-budget` and `--record-durations` still work on it.

## How the workers are chosen

`auto` asks pytest-xdist how many CPUs this process may use. On Linux that is the CPU affinity set, so `taskset -c 0-3 make test-unit` starts 4 workers; elsewhere it is the number of logical CPUs. That holds only while `psutil` is not installed. The result is capped at `TEST_WORKERS_MAX`, 18 by default, the CPU count the 5 minute goal is stated for. An empty `TEST_WORKERS_MAX` lifts the cap and uses every available CPU, which a machine with more CPUs may prefer. A number in `TEST_WORKERS` is used as given and is never capped.

pytest-xdist's own `PYTEST_XDIST_AUTO_NUM_WORKERS` overrides `auto`. A container CPU quota (cgroup `cpu.max`) is not detected, so a quota-limited container starts too many workers: slower, and it can make a timing sensitive test fail. Set `TEST_WORKERS` to the quota.

CI passes nothing, so each CI job runs `auto`. Every test target prints the result as one line near the end of the run (see [The time budget](#the-time-budget)), so each log shows the worker and CPU counts.

## Running one shard, and all of them

`make test-unit SHARD=2/4` runs the second of four shards. `I` counts from 1. The tests are dealt out longest first, using the seconds in `tests/durations.json`, so the shards take about equally long; the same `N` and the same files give the same shards in every process. `SHARD` applies to `make test-unit` and `make test-coverage`, not to `make test-release-tools`.

`make test-coverage SHARD=2/4` also writes its own coverage file, `.coverage.shard.2of4`, and neither prints a report nor enforces the 98% floor, because one shard covers only part of the code. Run every shard, then combine:

```bash
uv sync --locked
rm -f .coverage.shard.*
for shard in 1/4 2/4 3/4 4/4; do
  make test-coverage SHARD="$shard" TEST_WORKERS=4 &
done
wait
make test-coverage-combine
```

`make test-coverage-combine` merges every `.coverage.shard.*` file into `.coverage.main`, prints the report and fails below 98%. It fails when no shard file exists. `coverage combine` deletes the shard files it merges, so repeat the shards to retry after a failure under the floor. It also merges a stale `.coverage.shard.*` left by an abandoned run without a warning, which is why the loop starts with `rm -f`.

Each test target writes its own coverage file, so targets that run at the same time never overwrite each other: `.coverage.main` for `make test-coverage`, `.coverage.shard.<I>of<N>` for a shard and `.coverage.tools` for `make test-release-tools`, which keeps its 100% line and branch floor in one process. `make test-coverage` no longer writes `.coverage`. `.gitignore` ignores `.coverage.*`.

## Refreshing tests/durations.json

The file lists the tests that take 0.5 seconds or more, plus the weight of every other test (`default_seconds`). It is committed so that a clean checkout shards the same way. To refresh it, run the whole suite once, on a quiet machine, because it records the seconds that run measured:

```bash
make test-unit PYTEST_ARGS="--record-durations tests/durations.json"
```

The file is written only after a green run with nothing deselected. `--record-durations` refuses `--shard`, `-k`, `-m`, `--deselect` and `--lf`, and a path that is a directory or whose folder does not exist. A test missing from the file weighs `default_seconds`. An entry for a test that no longer exists is ignored, never an error, and a sharded run prints how many it ignored.

## Shuffling the order

`PYTEST_ARGS="--shuffle-seed 11"` fixes the order of the collected tests: the same seed gives the same order. Modules are shuffled, then the classes of a module, then the tests of a class, so a module-scoped fixture is built once per worker that runs a test of that module. With several workers each one runs a subset of the tests in that relative order, and the split changes from run to run; `TEST_WORKERS=0` gives the exact order. Without the option the order is the collection order. The run header and the test suite line show the seed.

## The time budget

Every test target passes `--time-budget $(TEST_BUDGET_SECONDS)`. It prints one line before the coverage report, from the process that controls the workers and not from each worker:

```text
test suite: 123.4 s of a 300 s budget, workers 8, CPUs 48, shard none, shuffle seed none
```

A slower run adds a `WARNING:` line, a `::warning::` annotation when `GITHUB_ACTIONS` is `true`, and a line appended to the file `GITHUB_STEP_SUMMARY` names when that is set; a file that cannot be written adds a `WARNING:` line saying so. The budget never changes the exit status. It measures the tests, not the lints, which run at the same time.

## make validate

`make validate` and `make pre-push-check` run the prerequisites of the gate at once, one job each (`VALIDATE_JOBS`). `make validate VALIDATE_JOBS=1` runs them one after another. Where make can (4.0 and later), the output of each target is shown when that target finishes; make 3.81 on macOS has no output sync, so output can interleave. The exit status is the same either way: any failing prerequisite makes make exit 2 and the closing line is not printed.

Run `uv sync --locked` once before it. Every `uv run` of the gate is `--locked`, and [releasing.md](releasing.md#why-every-ci-install-is---locked) says why.

## Tests that commit, and the commit hooks

A test that makes a commit pays for every commit hook installed on the machine, and nothing here switches a hook off. [Test git identity](test-git-identity.md) explains why a test lets git choose the identity. The cost goes down in two other ways. The repositories that many tests need are built once per worker, as a template, and each test gets a plain directory copy of it with its `origin` pointed at the copy and its identity probed; a copy runs no init, add, commit, fetch, branch, tag or push. The `tmp_repo_dir` fixture and the bare origins of `tests/test_integration/conftest.py` work this way. And the workers run in parallel.

A copy is not a fresh commit: it starts from the template's index. A test that depends on how git sees a clean tree builds its repository instead, as `tests/test_git_quarantine.py` does. A copy also leaves out one file, `objects/maintenance.lock` of a git directory. Git 2.55 and later hold that lock while the background maintenance that a commit, a fetch or the receiving end of a push starts keeps running, which can be after the command has returned, so a copy made right after a build could list the lock and find it gone.

## The sandbox proof

`tests/test_integration/test_agent_cannot_push.py` runs the sandbox runtime of Claude Code against planted fake credentials and a local origin that requires authentication, and shows that a hidden script reads no credential and cannot push. A Linux contributor needs node 20.11 or later with npm, `make install-sandbox-runtime` (it installs the pinned runtime under `.sandbox-runtime/`), and `bubblewrap`, `socat` and a `ripgrep` executable (`rg`) on `PATH`. Run it with:

```bash
uv run --locked pytest -m integration tests/test_integration/test_agent_cannot_push.py -q
```

The proof fails, and never skips, when the runtime or a tool is missing, and the message names the fix. A Linux machine
also needs a kernel that lets an unprivileged user make a user namespace:
[Agent sandbox on Linux](zero-to-ready.md#agent-sandbox-on-linux) says how to set it and keep it across a reboot, and in
a container the setting is the host's. devbench changes none of it, so one Linux machine may need a change to its host
before the proof can run. The proof runs in every `Tests` leg of CI, which installs the packages and the runtime and
lifts the restriction, and in a macOS job. The macOS job takes its interpreter from the `python-versions` job, as the
`Tests` legs do: it runs on the lowest supported Python (`make print-lowest-python`), because a newer interpreter can
lack a wheel for a locked dependency on macOS. On macOS the keychain case uses a temporary keychain in the home
directory of the test, which the test creates, makes the only keychain searched and deletes when it ends. The login
keychain of the person who runs the proof and its search list are never read or changed.

`tests/test_integration/test_agent_hides_sockets.py` runs the same runtime against the sockets of the machine: it needs
the pinned `srt` and Node.js as well as `bwrap`, `socat` and `rg`, fails and never skips when one is missing, and makes
short-lived sockets in the real temp directories, which it removes. Its tests are defined on Linux only.

## The Docker proof

`tests/test_integration/test_agent_docker.py` runs the sandbox runtime and the real Docker daemon of the machine through
the filtering proxy and shows what [Docker for agents](zero-to-ready.md#docker-for-agents) claims: a hidden script
cannot start a container that reads a credential, the daemon sockets cannot be reached from the sandbox, one session
cannot touch another's objects, the `docker` CLI reads no registry login, and the startup probe, a container that tries
the metadata address and a two-service compose project behave as described. A contributor machine needs a Docker daemon
that your user can reach, `docker` with the buildx and compose plugins installed system-wide, the requirements of
[The sandbox proof](#the-sandbox-proof), and network access to one image, the probe image. The daemon pulls that image
from Docker Hub, and the file pulls it more than once per run, so Docker Hub's pull limit applies to it (see
[What the probe checks](zero-to-ready.md#what-the-probe-checks)). GitHub states that Docker Hub's pull limit is not
applied to its hosted runners for a public image; a self-hosted runner is subject to it. The file fails, and never
skips, when one of these is missing, and the message names the fix. Run it with:

```bash
uv run --locked pytest -m integration tests/test_integration/test_agent_docker.py -q
```

The daemon is shared, so the file keeps to small limits: it holds a lock on a file in the system temp directory, so one
proof runs per machine; it makes at most three containers, one network and one volume at a time, each with a 64 MiB
limit, and no published port; and it removes only objects that carry its own session label (`devbench.session`), never
with a prune and never an image. The tests come in two tiers. Tier 1 needs a reachable daemon and no rule on the host.
Tier 2 needs a host that passes the startup probe, so on a cloud host it needs the two rules of
[Linux hosts in the cloud](zero-to-ready.md#linux-hosts-in-the-cloud); a host that fails the probe fails the tier 2
tests with the probe's own message, which names the check that failed.

## Measuring the gate

The target is `make validate` in under 5 minutes on at most 18 CPUs. Measure it like this, on a machine with no other pytest, mypy, ruff or gitleaks process running and a one-minute load average under 4:

1. Choose 18 CPUs, distinct cores first: `lscpu -p=CPU,CORE,SOCKET` lists them. Write the list as `<list>`.
2. Run `taskset -c <list> make validate` five times. `taskset` confines every process (workers, git, gitleaks, uv, the lints) to those CPUs, and `auto` then resolves to 18 on its own. `TEST_WORKERS=18` alone limits only the pytest workers; it is an approximation for a machine without `taskset`, not a measurement.
3. Run `make validate TEST_WORKERS_MAX=` five times to use every CPU.
4. Report the median and the range of each set, with `uptime` and `pgrep -fl pytest` taken at the start of each run, and say that commit hooks were on.

Where the 18 CPU median is 300 seconds or more, report the smallest CPU count that reaches under 300 seconds, found by repeating step 2 with 4, 8, 12, 18, 24 and 36 CPUs, or say that none did.
