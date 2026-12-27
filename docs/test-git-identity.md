# Test git identity

A test that creates a git repository never chooses the identity that repository commits as. Git chooses it, and a shared helper fills in a placeholder only where git has none. This page states the rule, the reason for it, and the unit test that enforces it.

## The rule

After `git init` or `git clone`, and before the first commit, merge, tag, rebase, `commit-tree` or `stash`, call `ensure_identity(repo)` from the shared helper [`tests/git_identity.py`](../tests/git_identity.py). Pass the same `env` the test runs git with, or leave it out when the test uses the process environment:

```python
from git_identity import ensure_identity

ensure_identity(repo_dir)
ensure_identity(repo_dir, env=git_env)
```

The helper lives on the test `pythonpath`, so a test imports it as `git_identity`. A clone does not copy its source's local configuration, so each clone needs its own call.

`ensure_identity` asks git which `user.name` and `user.email` it resolves for the repository, using the global file, `includeIf` sections and everything else a plain `git commit` would read. It writes a value only for a key git does not resolve, and it never reads, sets or clears a `GIT_*` variable. The fallback values are:

| Key | Fallback |
|-----|----------|
| `user.name` | `Test` |
| `user.email` | `test@example.invalid` |

The repository template that `tmp_repo_dir` copies (`_build_repository_template` in [`tests/conftest.py`](../tests/conftest.py)) shows the change. Before, the fixture chose an identity itself:

```python
subprocess.run(["git", "init"], cwd=repo_dir, capture_output=True, check=True)
subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, capture_output=True, check=True)
subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, capture_output=True, check=True)
# ... first commit
```

Those two `git config` calls are the pattern the rule removes. After, the fixture lets git choose and calls the helper:

```python
subprocess.run(["git", "init"], cwd=repo_dir, capture_output=True, check=True)
ensure_identity(repo_dir)
# ... first commit
```

## Why

An operator's Claude Code session may install a commit guard. The guard refuses a commit, or an annotated tag, whose author, committer or tagger is not the identity its policy expects for that folder. Every git process the session starts runs it, including the ones pytest starts. A test that sets its own identity commits as someone the policy does not expect, so the guard refuses it.

Git resolves the identity through the same policy, so a test that lets git choose commits as exactly the identity the guard expects, and the guard accepts it. A CI runner has no identity and no guard, so a repository there cannot commit until it has one. The helper writes the synthetic fallback in that case only.

The two environments side by side:

| Environment | Guard | Git identity | What happens in a test |
|-------------|-------|--------------|------------------------|
| Guarded laptop, Claude Code session | On | Resolved from the policy by folder | Git chooses. The fallback never runs. The guard accepts the commit. |
| CI runner | Off | None | `ensure_identity` writes the fallback into each repository. |

A plain terminal on a laptop with an identity in `~/.gitconfig` behaves like the first row without the guard: git chooses and the fallback never runs.

## What is never allowed

No test, fixture, helper or Makefile target does any of the following:

- Sets or clears a git identity or a config-selecting variable: `GIT_AUTHOR_*`, `GIT_COMMITTER_*` or `GIT_CONFIG_*`.
- Chooses an identity by another route: a `git config` call for `user.name` or `user.email`, a `-c` flag that sets either, or the `--author` argument.
- Passes `-c core.hooksPath`.
- Uses `--no-verify`.
- Switches hooks off for a test repository.

The guard is the operator's. A test never weakens it, and a refused commit is fixed by calling the helper, not by getting around the refusal.

Repo-location variables are outside this rule: `GIT_DIR`, `GIT_WORK_TREE` and `GIT_CEILING_DIRECTORIES`. Existing tests, for example [`tests/unit/test_release_ops.py`](../tests/unit/test_release_ops.py), clear or set them to keep git inside a temporary repository. None of them selects an identity or a hook, and the meta-test below does not check them.

## The meta-test that enforces it

[`tests/unit/test_no_hardcoded_git_identity.py`](../tests/unit/test_no_hardcoded_git_identity.py) scans every `*.py` file under `tests/` and fails, with one line per offending line, when a file does any of the following outside its allowlist:

| Kind in the message | What it flags |
|---------------------|---------------|
| `config call` | A `git config` call that names `user.name` or `user.email`. |
| `config flag` | A `-c` flag that sets `user.name` or `user.email`. |
| `environment variable` | `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME` or `GIT_COMMITTER_EMAIL`. |
| `author argument` | The `--author` argument to git. |
| `hook bypass` | `--no-verify`, `core.hooksPath`, or a `GIT_CONFIG_GLOBAL`, `GIT_CONFIG_NOSYSTEM`, `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_<n>` or `GIT_CONFIG_VALUE_<n>` key. |

The failure message, one line per hit:

```text
<path>:<line> sets a git identity (<kind>). Let git choose it: call git_identity.ensure_identity(repo) after `git init` and before the first commit.
```

The fix is always the one in the message: delete the identity setting and call the helper. An unreadable or non-UTF-8 file under `tests/` also fails the test, naming its path.

The allowlist holds exact paths, each with its reason in the test source:

| Entry | Reason |
|-------|--------|
| `tests/git_identity.py` | Writes the fallback identity when git resolves none. |
| `tests/unit/test_no_hardcoded_git_identity.py` | Builds its patterns from fragments so it never matches itself. |
| One line of `tests/unit/test_release_workflows.py` | Asserts the release workflow's bot-identity commands as strings and runs no git with them. The rest of the file is scanned like any other. |

The `hook bypass` kind has no allowlist entry: no file may contain it, including the three above.
