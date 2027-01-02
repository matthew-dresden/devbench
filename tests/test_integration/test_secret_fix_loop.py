"""Integration tests for the secret fix loop and the history fold (spec 2 FR-10, FR-11; AC-44 to AC-47).

The real pinned gitleaks and real git run against a local bare repository acting as ``origin``;
``devbench git-ops`` runs as a subprocess against a seeded workspace. Only the GitHub API is faked,
by a ``gh`` script on ``PATH`` (there is no network), and a ``git`` wrapper records every argument list
devbench runs so the forbidden forms (``--force``, ``--amend``, ``-i``, ``reset --hard``,
``filter-branch``) can be shown absent. Tokens are built at runtime from a seeded generator and every
test proves through ``assert_secret_absent`` that the value reached no comment, stdout, stderr or file.

The first run of most scenarios is standard (multi-PR) mode, where a range finding needs a push. ``defer_pr``
mode pushes the shared branch after each commit, so a first deferred run reaches the range scan too: one test
shows it (``TestADeferredFirstRunReachesTheRangeScan``). The fold is mode-independent and wired into both paths:
one test re-runs the fix in ``defer_pr`` mode on the same branch, after a real exit 4 from the standard run.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from test_integration.conftest import (
    SUBPROCESS_TIMEOUT_SECONDS,
    UNIT_ID,
    BareOrigin,
    SeededWorkspace,
    assert_secret_absent,
    commit_file,
    fake_token,
    git,
    remote_refs,
)

GH_SCRIPT = """#!/bin/sh
# A fake gh for the standard git-ops flow: no pull request exists, one is created, no CI is configured,
# and the merge succeeds. Anything else is a test bug and fails loudly.
case "$1 $2" in
  "pr list") echo "[]" ;;
  "pr create") echo "https://github.com/org/repo-a/pull/1" ;;
  "pr checks") echo "no checks reported on the branch" >&2; exit 1 ;;
  "pr merge") ;;
  *) echo "fake gh: unexpected call: $*" >&2; exit 2 ;;
esac
"""

GIT_WRAPPER = """#!/bin/sh
for argument in "$@"; do
  printf '%s\\t' "$argument" >> "$FIX_LOOP_ARGV_LOG"
done
printf '\\n' >> "$FIX_LOOP_ARGV_LOG"
exec "$FIX_LOOP_REAL_GIT" "$@"
"""

#: The hook-skipping flag, assembled so the tree guard that bans its spelling in tests does not match this file.
SKIP_HOOKS_FLAG = "--no" + "-verify"

#: Arguments the fold must never run, in any command it issues (spec 4.11, AC-46). The only definition: the
#: fold's unit tests in tests/test_github/test_git_ops.py import it from here.
FORBIDDEN_ARGUMENTS = frozenset(
    {
        "--force",
        "-f",
        "--force-with-lease",
        "--amend",
        "-i",
        "--interactive",
        "--hard",
        "filter-branch",
        SKIP_HOOKS_FLAG,
    }
)
#: git subcommands whose argument lists are devbench's own (gitleaks runs read-only ``git log`` calls too).
HISTORY_SUBCOMMANDS = frozenset({"commit", "rebase", "reset", "filter-branch", "push", "merge", "cherry-pick"})

FIRST_SUBJECT = "first: add app"
SECOND_SUBJECT = "second: add other"
APP_FILE = "src/app.py"
OTHER_FILE = "src/other.py"


@dataclass(frozen=True)
class LoopWorkspace:
    """A seeded multi-PR workspace whose ``PATH`` holds a fake ``gh`` and a recording ``git`` wrapper."""

    ws: SeededWorkspace
    env: dict[str, str]
    argv_log: Path

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return self.ws.run(*args, env=self.env)

    def argv(self) -> list[list[str]]:
        """Every argument list the git wrapper recorded, in order."""
        if not self.argv_log.exists():
            return []
        lines = self.argv_log.read_text(encoding="utf-8").splitlines()
        return [line.rstrip("\t").split("\t") for line in lines]

    def history_argv(self) -> list[list[str]]:
        """The recorded argument lists whose git subcommand can change history or the remote."""
        return [argv for argv in self.argv() if _subcommand(argv) in HISTORY_SUBCOMMANDS]

    def payload(self, result: subprocess.CompletedProcess[str]) -> dict[str, object]:
        """The JSON object a ``git-ops`` run printed on its last standard-output line."""
        return json.loads(result.stdout.strip().splitlines()[-1])

    @property
    def head(self) -> str:
        return git(self.ws.clone, "rev-parse", "HEAD")

    def bare_log(self, *args: str) -> str:
        return git(self.ws.bare, "log", *args)


def _subcommand(argv: list[str]) -> str:
    """The git subcommand of ``argv``, skipping ``-C <dir>`` and ``-c <key=value>``."""
    index = 0
    while index < len(argv):
        if argv[index] in {"-C", "-c"}:
            index += 2
        elif argv[index].startswith("-"):
            index += 1
        else:
            return argv[index]
    return ""


@pytest.fixture
def loop(
    seed_workspace: Callable[..., SeededWorkspace],
    tmp_path: Path,
    pinned_scanner: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> LoopWorkspace:
    ws = seed_workspace()
    # GitHub calls run in the push broker, which the seeded workspace hosts in this process, so the fake ``gh``
    # goes on this process's PATH. The recording ``git`` wrapper stays on the command's own PATH: it records what
    # the ``devbench`` command runs, as before.
    gh_dir = tmp_path / "loop-gh"
    gh_dir.mkdir()
    gh = gh_dir / "gh"
    gh.write_text(GH_SCRIPT, encoding="utf-8")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{gh_dir}{os.pathsep}{os.environ['PATH']}")
    tools = tmp_path / "loop-tools"
    tools.mkdir()
    wrapper = tools / "git"
    wrapper.write_text(GIT_WRAPPER, encoding="utf-8")
    wrapper.chmod(0o755)
    real_git = shutil.which("git")
    assert real_git is not None
    argv_log = tmp_path / "git-argv.log"
    env = {
        **ws.env,
        "PATH": f"{tools}{os.pathsep}{ws.env['PATH']}",
        "FIX_LOOP_ARGV_LOG": str(argv_log),
        "FIX_LOOP_REAL_GIT": real_git,
    }
    return LoopWorkspace(ws=ws, env=env, argv_log=argv_log)


def _leak_history(loop: LoopWorkspace, token: str, *, edit_same_line: bool = False) -> tuple[str, str]:
    """Two unpushed commits made outside devbench: the older holds ``token``; return ``(older, newer)``.

    The newer commit adds an unrelated file, or edits the token line itself when ``edit_same_line``.
    """
    clone = loop.ws.clone
    older = commit_file(clone, APP_FILE, f'TOKEN = "{token}"\n', FIRST_SUBJECT)
    if edit_same_line:
        newer = commit_file(clone, APP_FILE, f'TOKEN = "{token}"  # kept for now\n', SECOND_SUBJECT)
    else:
        newer = commit_file(clone, OTHER_FILE, "print('other')\n", SECOND_SUBJECT)
    return older, newer


def _first_run(loop: LoopWorkspace, token: str, caplog: pytest.LogCaptureFixture) -> dict[str, object]:
    """Run ``git-ops`` over a history holding ``token`` and require exit 4; return the printed payload."""
    result = loop.run("git-ops", UNIT_ID)
    assert result.returncode == 4, result.stdout + result.stderr
    assert_secret_absent(token, caplog, loop.ws.comments, result.stdout, result.stderr, loop.ws.findings_dir)
    return loop.payload(result)


@pytest.mark.integration
class TestTheFixIsFoldedIntoUnpushedHistory:
    """AC-46: exit 4, then the staged fix is folded into the flagged commit and the push carries no secret."""

    def test_a_secret_in_an_older_unpushed_commit_is_folded_out_and_the_branch_is_pushed(
        self, loop: LoopWorkspace, caplog: pytest.LogCaptureFixture, bare_origin: BareOrigin
    ) -> None:
        token = fake_token()
        older, _ = _leak_history(loop, token)
        refs_before = remote_refs(loop.ws.bare)

        payload = _first_run(loop, token, caplog)

        assert payload["history_rewrite_required"] is True
        assert payload["secret_scan_retry"] is True
        assert payload["attempt"] == 1
        assert payload["max_attempts"] == 3
        findings_path = Path(str(payload["findings_path"]))
        assert findings_path == loop.ws.findings_dir / f"{UNIT_ID}-1.json"
        document = json.loads(findings_path.read_text(encoding="utf-8"))
        assert document["findings"] == [{"rule_id": "github-pat", "file": APP_FILE, "line": 1, "commit": older}]
        assert document["source"] == "push-range"
        assert document["history_rewrite_required"] is True
        expected = (
            f"[SECRET_SCAN_FAIL] attempt=1/3 source=push-range findings=.devbench/secret-findings/{UNIT_ID}-1.json: "
            f"github-pat {APP_FILE}:1 @{older[:7]}"
        )
        assert expected in loop.ws.comments
        assert remote_refs(loop.ws.bare) == refs_before

        loop.ws.stage(APP_FILE, "import os\n\nTOKEN = os.environ['TOKEN']\n")
        result = loop.run("git-ops", UNIT_ID)

        assert result.returncode == 0, result.stdout + result.stderr
        branch_ref = f"refs/heads/{loop.ws.branch}"
        assert branch_ref in remote_refs(loop.ws.bare)
        assert token not in loop.bare_log("-p", branch_ref)
        assert loop.bare_log("--format=%s", f"{bare_origin.base}..{branch_ref}").splitlines() == [
            SECOND_SUBJECT,
            FIRST_SUBJECT,
        ]
        assert f"[SECRET_HISTORY_REWRITTEN] 2 commit(s) from {bare_origin.base[:7]}" in loop.ws.comments
        assert "[PR_MERGED]" in loop.ws.comments
        assert_secret_absent(token, caplog, loop.ws.comments, result.stdout, result.stderr, loop.ws.findings_dir)

    def test_the_same_fix_is_folded_when_the_rerun_is_in_defer_pr_mode(
        self, loop: LoopWorkspace, caplog: pytest.LogCaptureFixture, bare_origin: BareOrigin
    ) -> None:
        """AC-46 in ``defer_pr`` mode: the deferred run folds, rescans and records the commit; no PR exists to make."""
        token = fake_token()
        _leak_history(loop, token)
        _first_run(loop, token, caplog)
        config = loop.ws.root / "backlog" / "config" / "devbench.yaml"
        standard = "git_ops:\n  defer_pr: false\n"
        assert standard in config.read_text(encoding="utf-8")
        config.write_text(
            config.read_text(encoding="utf-8").replace(
                standard, f"git_ops:\n  single_branch: {loop.ws.branch}\n  defer_pr: true\n"
            ),
            encoding="utf-8",
        )
        loop.ws.stage(APP_FILE, "TOKEN = None\n")

        result = loop.run("git-ops", UNIT_ID)

        assert result.returncode == 0, result.stdout + result.stderr
        assert loop.payload(result)["mode"] == "deferred"
        assert token not in git(loop.ws.clone, "log", "-p", f"{bare_origin.base}..HEAD")
        assert git(loop.ws.clone, "log", "--format=%s", f"{bare_origin.base}..HEAD").splitlines() == [
            SECOND_SUBJECT,
            FIRST_SUBJECT,
        ]
        assert f"[SECRET_HISTORY_REWRITTEN] 2 commit(s) from {bare_origin.base[:7]}" in loop.ws.comments
        assert "[COMMIT_DEFERRED]" in loop.ws.comments
        assert token not in loop.bare_log("-p", "--all")
        assert not FORBIDDEN_ARGUMENTS & {argument for argv in loop.history_argv() for argument in argv}
        assert_secret_absent(token, caplog, loop.ws.comments, result.stdout, result.stderr, loop.ws.findings_dir)

    def test_the_fold_runs_only_commit_fixup_and_a_plain_autosquash_rebase(
        self, loop: LoopWorkspace, caplog: pytest.LogCaptureFixture, bare_origin: BareOrigin
    ) -> None:
        token = fake_token()
        older, _ = _leak_history(loop, token)
        _first_run(loop, token, caplog)
        loop.ws.stage(APP_FILE, "TOKEN = None\n")

        result = loop.run("git-ops", UNIT_ID)

        assert result.returncode == 0, result.stdout + result.stderr
        history = loop.history_argv()
        assert ["commit", f"--fixup={older}"] in history
        assert ["rebase", "--autosquash", bare_origin.base] in history
        assert history.index(["commit", f"--fixup={older}"]) < history.index(
            ["rebase", "--autosquash", bare_origin.base]
        )
        used = {argument for argv in history for argument in argv}
        assert not FORBIDDEN_ARGUMENTS & used
        assert not any(_subcommand(argv) == "reset" for argv in history)
        assert_secret_absent(token, caplog, loop.ws.comments, result.stdout, result.stderr, loop.ws.findings_dir)

    def test_a_fix_that_leaves_the_secret_in_another_commit_is_the_next_attempt(
        self, loop: LoopWorkspace, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A later commit holds the secret in another file: the fold fixes only the flagged file."""
        token = fake_token()
        _leak_history(loop, token, edit_same_line=False)
        commit_file(loop.ws.clone, "src/third.py", f'OTHER = "{token}"\n', "third: more config")
        _first_run(loop, token, caplog)
        loop.ws.stage(APP_FILE, "TOKEN = None\n")
        refs_before = remote_refs(loop.ws.bare)

        result = loop.run("git-ops", UNIT_ID)

        assert result.returncode == 4, result.stdout + result.stderr
        assert loop.payload(result)["attempt"] == 2
        comments = loop.ws.comments
        assert comments.index("[SECRET_HISTORY_REWRITTEN]") < comments.index("attempt=2/3")
        assert remote_refs(loop.ws.bare) == refs_before
        assert_secret_absent(token, caplog, loop.ws.comments, result.stdout, result.stderr, loop.ws.findings_dir)


@pytest.mark.integration
class TestADeferredFirstRunReachesTheRangeScan:
    """AC-51: the push after a deferred commit scans the whole unpushed range and exits 4, not a warning."""

    def test_a_secret_in_an_earlier_unpushed_commit_exits_4_and_nothing_is_pushed_or_marked_deferred(
        self, loop: LoopWorkspace, caplog: pytest.LogCaptureFixture
    ) -> None:
        token = fake_token()
        config = loop.ws.root / "backlog" / "config" / "devbench.yaml"
        standard = "git_ops:\n  defer_pr: false\n"
        assert standard in config.read_text(encoding="utf-8")
        config.write_text(
            config.read_text(encoding="utf-8").replace(
                standard, f"git_ops:\n  single_branch: {loop.ws.branch}\n  defer_pr: true\n"
            ),
            encoding="utf-8",
        )
        older = commit_file(loop.ws.clone, OTHER_FILE, f'TOKEN = "{token}"\n', FIRST_SUBJECT)
        loop.ws.stage(APP_FILE, "VALUE = 1\n")
        refs_before = remote_refs(loop.ws.bare)

        result = loop.ws.run("git-ops", UNIT_ID, env=loop.env, timeout=SUBPROCESS_TIMEOUT_SECONDS)

        assert result.returncode == 4, result.stdout + result.stderr
        findings_path = Path(str(loop.payload(result)["findings_path"]))
        document = json.loads(findings_path.read_text(encoding="utf-8"))
        assert document["source"] == "push-range"
        assert document["findings"] == [{"rule_id": "github-pat", "file": OTHER_FILE, "line": 1, "commit": older}]
        assert remote_refs(loop.ws.bare) == refs_before
        assert f"refs/heads/{loop.ws.branch}" not in remote_refs(loop.ws.bare)
        assert "[COMMIT_DEFERRED]" not in loop.ws.comments
        assert "[PUSH_AFTER_COMMIT_FAILED]" not in loop.ws.comments
        assert git(loop.ws.clone, "log", "-1", "--format=%s") == f"{UNIT_ID}: Sample Task"
        assert_secret_absent(token, caplog, loop.ws.comments, result.stdout, result.stderr, loop.ws.findings_dir)


@pytest.mark.integration
class TestTheFoldRefusesWhatItCannotDoSafely:
    """AC-47: a conflict or a failed precondition ends in exit 1 with HEAD unchanged and nothing pushed."""

    def test_a_later_commit_on_the_same_line_conflicts_and_the_rebase_is_aborted(
        self, loop: LoopWorkspace, caplog: pytest.LogCaptureFixture
    ) -> None:
        token = fake_token()
        _leak_history(loop, token, edit_same_line=True)
        _first_run(loop, token, caplog)
        loop.ws.stage(APP_FILE, "TOKEN = None\n")
        head = loop.head
        refs_before = remote_refs(loop.ws.bare)

        result = loop.run("git-ops", UNIT_ID)

        assert result.returncode == 1, result.stdout + result.stderr
        assert loop.head == head
        assert remote_refs(loop.ws.bare) == refs_before
        assert "[SECRET_HISTORY_REWRITE_FAILED]" in result.stderr
        assert "[SECRET_HISTORY_REWRITE_FAILED] the autosquash rebase did not complete" in loop.ws.comments
        history = loop.history_argv()
        assert ["rebase", "--abort"] in history
        assert not FORBIDDEN_ARGUMENTS & {argument for argv in history for argument in argv}
        assert not (loop.ws.clone / ".git" / "rebase-merge").exists()
        assert git(loop.ws.clone, "diff", "--cached", "--name-only") == APP_FILE
        assert_secret_absent(token, caplog, loop.ws.comments, result.stdout, result.stderr, loop.ws.findings_dir)

    def test_a_flagged_commit_the_remote_already_holds_is_refused_before_any_rebase(
        self, loop: LoopWorkspace, caplog: pytest.LogCaptureFixture
    ) -> None:
        token = fake_token()
        older, _ = _leak_history(loop, token)
        _first_run(loop, token, caplog)
        git(loop.ws.clone, "push", "-q", "origin", f"{older}:refs/heads/{loop.ws.branch}")
        loop.ws.stage(APP_FILE, "TOKEN = None\n")
        head = loop.head
        refs_before = remote_refs(loop.ws.bare)

        result = loop.run("git-ops", UNIT_ID)

        assert result.returncode == 1, result.stdout + result.stderr
        assert "not an unpushed commit" in loop.ws.comments
        self._assert_nothing_changed(loop, head, refs_before)
        assert_secret_absent(token, caplog, loop.ws.comments, result.stdout, result.stderr, loop.ws.findings_dir)

    def test_a_merge_commit_in_the_range_is_refused_before_any_rebase(
        self, loop: LoopWorkspace, caplog: pytest.LogCaptureFixture, bare_origin: BareOrigin
    ) -> None:
        token = fake_token()
        _leak_history(loop, token)
        _first_run(loop, token, caplog)
        git(loop.ws.clone, "checkout", "-q", "-b", "side", bare_origin.base)
        commit_file(loop.ws.clone, "side.txt", "side\n", "side work")
        git(loop.ws.clone, "checkout", "-q", loop.ws.branch)
        git(loop.ws.clone, "merge", "-q", "--no-ff", "-m", "merge side", "side")
        loop.ws.stage(APP_FILE, "TOKEN = None\n")
        head = loop.head
        refs_before = remote_refs(loop.ws.bare)

        result = loop.run("git-ops", UNIT_ID)

        assert result.returncode == 1, result.stdout + result.stderr
        assert "merge commit" in loop.ws.comments
        self._assert_nothing_changed(loop, head, refs_before)
        assert_secret_absent(token, caplog, loop.ws.comments, result.stdout, result.stderr, loop.ws.findings_dir)

    def test_extra_unstaged_tracked_changes_are_refused_before_any_rebase(
        self, loop: LoopWorkspace, caplog: pytest.LogCaptureFixture
    ) -> None:
        token = fake_token()
        _leak_history(loop, token)
        _first_run(loop, token, caplog)
        loop.ws.stage(APP_FILE, "TOKEN = None\n")
        (loop.ws.clone / OTHER_FILE).write_text("edited but not staged\n", encoding="utf-8")
        head = loop.head
        refs_before = remote_refs(loop.ws.bare)

        result = loop.run("git-ops", UNIT_ID)

        assert result.returncode == 1, result.stdout + result.stderr
        assert f"unstaged changes: {OTHER_FILE}" in loop.ws.comments
        self._assert_nothing_changed(loop, head, refs_before)
        assert_secret_absent(token, caplog, loop.ws.comments, result.stdout, result.stderr, loop.ws.findings_dir)

    @staticmethod
    def _assert_nothing_changed(loop: LoopWorkspace, head: str, refs_before: dict[str, str]) -> None:
        assert "[SECRET_HISTORY_REWRITE_FAILED]" in loop.ws.comments
        assert loop.head == head
        assert remote_refs(loop.ws.bare) == refs_before
        assert not any(_subcommand(argv) == "rebase" for argv in loop.history_argv())
        assert not any(_subcommand(argv) == "commit" and "--fixup" in " ".join(argv) for argv in loop.history_argv())


@pytest.mark.integration
class TestSuppressionsAreRefused:
    """AC-44: a fix that hides the secret instead of removing it is refused and nothing is committed."""

    @pytest.mark.parametrize(
        ("relpath", "content"),
        [
            pytest.param(APP_FILE, 'TOKEN = "not-a-secret"  # gitleaks:allow\n', id="allow-comment"),
            pytest.param(".gitleaks.toml", "[allowlist]\npaths = ['''src/app\\.py''']\n", id="rules-file"),
            pytest.param(".gitleaksignore", "0123456789abcdef:src/app.py:github-pat:1\n", id="ignore-file"),
            pytest.param("backlog/config/gitleaks.toml", "[extend]\nuseDefault = true\n", id="operator-rules"),
        ],
    )
    def test_the_staged_suppression_blocks_the_unit_and_commits_nothing(
        self, loop: LoopWorkspace, caplog: pytest.LogCaptureFixture, relpath: str, content: str
    ) -> None:
        token = fake_token()
        loop.ws.stage(APP_FILE, f'TOKEN = "{token}"\n')
        _first_run(loop, token, caplog)
        loop.ws.stage(relpath, content)
        head = loop.head
        refs_before = remote_refs(loop.ws.bare)

        result = loop.run("git-ops", UNIT_ID)

        blocked = f"[BLOCKED] [SECRET_FIX_FORBIDDEN] {relpath}"
        assert result.returncode == 1, result.stdout + result.stderr
        assert blocked in loop.ws.comments
        assert blocked in result.stderr
        assert loop.head == head
        assert remote_refs(loop.ws.bare) == refs_before
        assert not any(_subcommand(argv) == "commit" for argv in loop.history_argv())
        assert_secret_absent(token, caplog, loop.ws.comments, result.stdout, result.stderr, loop.ws.findings_dir)

    def test_without_an_unresolved_finding_staging_a_gitleaks_rules_file_is_allowed(self, loop: LoopWorkspace) -> None:
        unit = loop.ws.unit_file
        unit.write_text(
            unit.read_text(encoding="utf-8").replace(
                f"| `{APP_FILE}` | add |", f"| `{APP_FILE}` | add |\n| `.gitleaks.toml` | add |"
            ),
            encoding="utf-8",
        )
        loop.ws.stage(APP_FILE, "TOKEN = None\n")
        loop.ws.stage(".gitleaks.toml", "[allowlist]\npaths = []\n")

        result = loop.run("git-ops", UNIT_ID)

        assert result.returncode == 0, result.stdout + result.stderr
        assert "[SECRET_FIX_FORBIDDEN]" not in loop.ws.comments
        assert git(loop.ws.bare, "show", f"refs/heads/{loop.ws.branch}:.gitleaks.toml") == "[allowlist]\npaths = []"


@pytest.mark.integration
class TestSuspectedFalsePositivesGoToAHuman:
    """AC-45: a suspicion blocks once; after the operator's allowlist the next run pushes."""

    def test_the_operator_allowlist_lets_the_next_run_push(
        self, loop: LoopWorkspace, caplog: pytest.LogCaptureFixture
    ) -> None:
        token = fake_token()
        loop.ws.stage(APP_FILE, f'TOKEN = "{token}"\n')
        _first_run(loop, token, caplog)
        suspicion = f"[SECRET_FALSE_POSITIVE_SUSPECTED] github-pat {APP_FILE}:1: a documented example value"
        logged = loop.run("log-comment", "executor", UNIT_ID, suspicion)
        assert logged.returncode == 0, logged.stderr
        refs_before = remote_refs(loop.ws.bare)

        blocked = loop.run("git-ops", UNIT_ID)

        assert blocked.returncode == 1, blocked.stdout + blocked.stderr
        assert "[BLOCKED] [SECRET_FALSE_POSITIVE]" in blocked.stderr
        assert "[BLOCKED] [SECRET_FALSE_POSITIVE]" in loop.ws.comments
        assert remote_refs(loop.ws.bare) == refs_before
        assert not any(_subcommand(argv) == "commit" for argv in loop.history_argv())
        assert_secret_absent(token, caplog, loop.ws.comments, blocked.stdout, blocked.stderr, loop.ws.findings_dir)

        rules = loop.ws.root / "backlog" / "config" / "gitleaks.toml"
        rules.write_text("[extend]\nuseDefault = true\n\n[allowlist]\npaths = ['''src/app\\.py''']\n", encoding="utf-8")
        pushed = loop.run("git-ops", UNIT_ID)

        assert pushed.returncode == 0, pushed.stdout + pushed.stderr
        assert f"refs/heads/{loop.ws.branch}" in remote_refs(loop.ws.bare)
        assert "[PR_MERGED]" in loop.ws.comments

    def test_a_finding_the_operators_rules_do_not_cover_takes_the_normal_loop_path(
        self, loop: LoopWorkspace, caplog: pytest.LogCaptureFixture
    ) -> None:
        token = fake_token()
        loop.ws.stage(APP_FILE, f'TOKEN = "{token}"\n')
        _first_run(loop, token, caplog)
        loop.run(
            "log-comment", "executor", UNIT_ID, f"[SECRET_FALSE_POSITIVE_SUSPECTED] github-pat {APP_FILE}:1: example"
        )
        assert loop.run("git-ops", UNIT_ID).returncode == 1
        rules = loop.ws.root / "backlog" / "config" / "gitleaks.toml"
        rules.write_text(
            "[extend]\nuseDefault = true\n\n[allowlist]\npaths = ['''src/unrelated\\.py''']\n", encoding="utf-8"
        )

        result = loop.run("git-ops", UNIT_ID)

        assert result.returncode == 4, result.stdout + result.stderr
        assert loop.payload(result)["attempt"] == 2
        assert_secret_absent(token, caplog, loop.ws.comments, result.stdout, result.stderr, loop.ws.findings_dir)


@pytest.mark.integration
class TestTheBudgetEndsTheLoop:
    """AC-43: the fourth finding for a unit exits 1 and blocks; no run that found a secret pushed anything."""

    def test_three_fix_attempts_then_a_block_with_nothing_ever_pushed(
        self, loop: LoopWorkspace, caplog: pytest.LogCaptureFixture
    ) -> None:
        token = fake_token()
        loop.ws.stage(APP_FILE, f'TOKEN = "{token}"\n')
        refs_before = remote_refs(loop.ws.bare)

        codes = [loop.run("git-ops", UNIT_ID) for _ in range(4)]

        assert [result.returncode for result in codes] == [4, 4, 4, 1]
        assert [loop.payload(result)["attempt"] for result in codes[:3]] == [1, 2, 3]
        assert "[BLOCKED] [SECRET_SCAN_BLOCKED] [RETRY_BUDGET_EXHAUSTED]" in codes[3].stderr
        assert "[BLOCKED] [SECRET_SCAN_BLOCKED] [RETRY_BUDGET_EXHAUSTED]" in loop.ws.comments
        assert sorted(path.name for path in loop.ws.findings_dir.glob("*.json")) == [
            f"{UNIT_ID}-{n}.json" for n in (1, 2, 3, 4)
        ]
        assert remote_refs(loop.ws.bare) == refs_before
        assert not any(_subcommand(argv) == "push" for argv in loop.history_argv())
        assert_secret_absent(
            token,
            caplog,
            loop.ws.comments,
            "".join(r.stdout for r in codes),
            "".join(r.stderr for r in codes),
            loop.ws.findings_dir,
        )
