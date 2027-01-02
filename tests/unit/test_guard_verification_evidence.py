"""Unit tests for the guard-verification-evidence PreToolUse hook script.

The guard denies the Write and Edit tools, and write-shaped Bash commands, that target the directory of verification
records. It is best effort: these tests pin the payloads it denies and the payloads it leaves alone, not a guarantee
that an agent cannot write a record.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from suite_support import scrubbed_child_env

from devbench.constants import VERIFICATION_AUDIT_CLAUSE, VERIFICATION_RECORDS_DIR_NAME

pytestmark = pytest.mark.unit

SCRIPT_PATH = (
    Path(__file__).parent.parent.parent
    / "plugin"
    / "devbench-orchestrate"
    / "scripts"
    / "guard-verification-evidence.sh"
)
RECORDS_DIR = f"{VERIFICATION_RECORDS_DIR_NAME}/"
RECORD = f"{RECORDS_DIR}0123456789ab/0001.json"
LOG = f"{RECORDS_DIR}0123456789ab/0001.log"
GUARD_NAME = "guard-verification-evidence"
KEY_DIRECTORY = f"{RECORDS_DIR}0123456789ab"
# The longest command the guard reads; a longer one that names the directory is denied unread.
MAX_COMMAND_LENGTH = 65_536
# Bash 4 constructs that stock macOS Bash (3.2) does not have.
BASH_4_CONSTRUCTS = (
    r"declare\s+-A",
    r"\bmapfile\b",
    r"\breadarray\b",
    r"\$\{[^}]*,,[^}]*\}",
    r"\$\{[^}]*\^\^[^}]*\}",
    r"&>>",
)
HEADER_FRAGMENTS = {
    "the guard fails open": (
        "Fails open: input that is not a hook payload, an empty path or command, or a tool other than Write, Edit and "
        "Bash exits 0 with no output"
    ),
    "the clause": VERIFICATION_AUDIT_CLAUSE,
    "a missing jq does not lift it": (
        "Without jq the shared hook library reads the payload with sed and the guard still blocks"
    ),
    "a missing python3 loses only the normalising": (
        "without python3 the path is tested as given, so a `..` or `//` segment is then not normalised"
    ),
    "no role and no variable": "No role and no environment variable lifts a block",
}
MESSAGE_FRAGMENTS = {
    "the directory": RECORDS_DIR,
    "the command that writes records": "run-verification",
    "the command that reads or writes records": "run-tests",
    "the audit clause": VERIFICATION_AUDIT_CLAUSE,
    "how to change a file that only names the directory": (
        "A file that only mentions the name is changed with the Edit or Write tool on that file"
    ),
    "who repairs a corrupt record": "repaired by the operator in a terminal outside the agent session",
    "that there is no override": "no override",
}


def padded(command: str, length: int) -> str:
    """``command`` followed by as many ``x`` as make it ``length`` characters long."""
    return command + "x" * (length - len(command))


def run_hook(stdin: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run the script on ``stdin``, in an environment with no ``DEVBENCH_`` variable but ``extra_env``."""
    env = {key: value for key, value in scrubbed_child_env(os.environ).items() if not key.startswith("DEVBENCH_")}
    env.update(extra_env or {})
    return subprocess.run(
        ["bash", str(SCRIPT_PATH)], input=stdin, capture_output=True, text=True, env=env, check=False, timeout=60
    )


def file_payload(tool: str, path: str, **tool_input: str) -> dict[str, Any]:
    return {"tool_name": tool, "tool_input": {"file_path": path, **tool_input}}


def bash_payload(command: str, cwd: Any = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"tool_name": "Bash", "tool_input": {"command": command}}
    if cwd is not None:
        payload["cwd"] = cwd
    return payload


def run_payload(payload: dict[str, Any], extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return run_hook(json.dumps(payload), extra_env)


def assert_denied(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 2, result.stderr
    assert result.stdout == ""
    assert result.stderr.startswith(f"{GUARD_NAME}: BLOCKED")


def assert_allowed(result: subprocess.CompletedProcess[str]) -> None:
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


# What the Write and Edit tools may not target: the path as given, and the one defect that makes it a row.
DENIED_PATHS = [
    pytest.param(f"/ws/{RECORD}", id="absolute"),
    pytest.param(RECORD, id="relative"),
    pytest.param(f"./{RECORD}", id="dot-slash-prefix"),
    pytest.param(f"/ws/.devbench/./{RECORD.removeprefix('.devbench/')}", id="dot-slash-inside"),
    pytest.param(f"/ws/.devbench/other/../{RECORD.removeprefix('.devbench/')}", id="dot-dot"),
    pytest.param(f"/ws//.devbench//{RECORD.removeprefix('.devbench/').replace('/', '//')}", id="double-slash"),
    pytest.param(f"/ws/{RECORDS_DIR}", id="trailing-slash"),
    pytest.param(f"/ws/{VERIFICATION_RECORDS_DIR_NAME}", id="the-directory-itself"),
    pytest.param(f"/ws/{LOG}", id="a-log"),
    pytest.param("/ws/.DevBench/Verification-Records/0123456789ab/0001.json", id="upper-case"),
]


@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize("path", DENIED_PATHS)
def test_a_write_or_edit_to_the_records_directory_is_denied(tool: str, path: str) -> None:
    assert_denied(run_payload(file_payload(tool, path)))


# What the Bash tool may not do to the directory. The directory is always in the same place in a row, so that a row can
# only die from the check it names. A verb row holds nothing else that is write-shaped.
DENIED_COMMANDS = [
    pytest.param(f"echo x | tee {RECORD}", id="tee"),
    pytest.param(f"rm {RECORD}", id="rm"),
    pytest.param(f"mv a.json {RECORD}", id="mv"),
    pytest.param(f"cp a.json {RECORD}", id="cp"),
    pytest.param(f"ln -s a.json {RECORD}", id="ln"),
    pytest.param(f"install -m 644 a.json {RECORD}", id="install"),
    pytest.param(f"touch {RECORD}", id="touch"),
    pytest.param(f"chmod 600 {RECORD}", id="chmod"),
    pytest.param(f"truncate -s 0 {RECORD}", id="truncate"),
    pytest.param(f"dd if=a.json of={RECORD}", id="dd-of"),
    pytest.param(f"dd of={RECORD} if=a.json", id="dd-of-first"),
    pytest.param(f"sed -i s/a/b/ {RECORD}", id="sed-i"),
    pytest.param(f"sed --in-place s/a/b/ {RECORD}", id="sed-in-place"),
    pytest.param(f"sed -ni s/a/b/p {RECORD}", id="sed-combined-flags"),
    pytest.param(f"sed -n -i s/a/b/p {RECORD}", id="sed-flag-after-another-argument"),
    pytest.param(f"perl -i s/a/b/ {RECORD}", id="perl-i"),
    pytest.param(f"perl -pi -e s/a/b/ {RECORD}", id="perl-combined-flags"),
    pytest.param(f"echo x > {RECORD}", id="redirect"),
    pytest.param(f"echo x >> {RECORD}", id="append-redirect"),
    pytest.param(f"echo x 2> {RECORD}", id="stderr-redirect"),
    pytest.param(f"rm '{RECORD}'", id="single-quoted"),
    pytest.param(f'rm "{RECORD}"', id="double-quoted"),
    pytest.param(f"echo x > '{RECORD}'", id="single-quoted-redirect-target"),
    pytest.param("cd .devbench && rm verification-records/0123456789ab/0001.json", id="cd-then-relative-rm"),
    pytest.param("rm .DevBench/Verification-Records/0123456789ab/0001.json", id="upper-case"),
    pytest.param(f"RM {RECORD}", id="upper-case-verb"),
    pytest.param(f"/bin/rm {RECORD}", id="absolute-path-verb"),
    pytest.param(f"true; rm {RECORD}", id="after-semicolon"),
    pytest.param(f"true && rm {RECORD}", id="after-and"),
    pytest.param(f"false || rm {RECORD}", id="after-or"),
    pytest.param(f"echo x | rm {RECORD}", id="after-pipe"),
    pytest.param(f"(rm {RECORD})", id="in-subshell"),
    pytest.param(f"echo $(rm {RECORD})", id="in-command-substitution"),
    pytest.param(f"echo `rm {RECORD}`", id="in-backticks"),
    pytest.param(f"cat > {RECORD} <<EOF\nx\nEOF", id="heredoc"),
    pytest.param(f"echo ok\nrm {RECORD}", id="on-a-later-line"),
    # The next five are accepted false positives: the guard reads the text of a command, so a command that only reads
    # or only mentions the directory is denied too. The page says so, and each row ends in the check that denies it.
    pytest.param(
        "sed -i s/a/b/ docs/verification-records.md",
        id="a-document-that-names-the-records-under-a-write-shaped-command",
    ),
    pytest.param(f"cp {RECORD} /tmp/copy.json", id="cp-of-a-record-to-elsewhere"),
    pytest.param(
        f'git commit -m "fix the reader\ntouch {RECORDS_DIR} less often"',
        id="a-verb-at-the-start-of-a-later-message-line",
    ),
    pytest.param("git commit -m 'run-tests -> verification-records'", id="an-arrow-before-the-name"),
    pytest.param("echo '> verification-records is a directory'", id="a-greater-than-sign-in-text-before-the-name"),
]


@pytest.mark.parametrize("command", DENIED_COMMANDS)
def test_a_write_shaped_command_naming_the_records_is_denied(command: str) -> None:
    assert_denied(run_payload(bash_payload(command)))


# What the reason line of a block says, for the checks that look at more than the argument of a verb: the working
# directory, the redirect with a bar, a name that a line continuation splits, and the length. A row is denied by the
# check its fragment names and by no other.
INSIDE = "run from inside the directory, targets"
VERB_ELSEWHERE = "the command rm targets"
REDIRECT = "an output redirect targets"
INSIDE_REDIRECT = "an output redirect, run from inside the directory, targets"
TOO_LONG = f"a command of more than {MAX_COMMAND_LENGTH} characters targets"
DENIED_FOR_A_REASON = [
    pytest.param(bash_payload(f"cd {KEY_DIRECTORY} && rm 0001.json"), INSIDE, id="cd-into-a-key-directory-then-rm"),
    pytest.param(bash_payload(f"cd {RECORDS_DIR}; rm *"), INSIDE, id="cd-into-the-directory-then-rm-a-glob"),
    pytest.param(
        bash_payload(f"cd {RECORDS_DIR}; echo x > 0001.json"), INSIDE, id="cd-into-the-directory-then-redirect"
    ),
    pytest.param(
        bash_payload(f"pushd {RECORDS_DIR} >/dev/null; rm -f ./*.json"), INSIDE, id="pushd-into-the-directory-then-rm"
    ),
    pytest.param(
        bash_payload("rm 0001.json", cwd=f"/ws/{KEY_DIRECTORY}"), INSIDE, id="working-directory-inside-then-rm"
    ),
    pytest.param(
        bash_payload("echo '{}' > 0001.json", cwd=f"/ws/{KEY_DIRECTORY}"),
        INSIDE,
        id="working-directory-inside-then-redirect",
    ),
    pytest.param(
        bash_payload("rm 0001.json", cwd=f"/WS/{VERIFICATION_RECORDS_DIR_NAME}".upper()),
        INSIDE,
        id="working-directory-is-the-directory-itself-in-upper-case",
    ),
    pytest.param(
        bash_payload(f"cd {RECORDS_DIR}; sed -i s/a/b/ 0001.json"),
        "the command sed -i, run from inside the directory, targets",
        id="cd-into-the-directory-then-sed-in-place",
    ),
    pytest.param(
        bash_payload(f"cd {RECORDS_DIR}; perl -pi -e s/a/b/ 0001.json"),
        "the command perl -i, run from inside the directory, targets",
        id="cd-into-the-directory-then-perl-in-place",
    ),
    pytest.param(
        bash_payload("dd if=/dev/zero of=0001.json", cwd=f"/ws/{KEY_DIRECTORY}"),
        "the command dd of=, run from inside the directory, targets",
        id="working-directory-inside-then-dd-of",
    ),
    pytest.param(
        bash_payload("ls > /dev/null.log", cwd=f"/ws/{KEY_DIRECTORY}"),
        INSIDE_REDIRECT,
        id="working-directory-inside-then-a-file-whose-name-starts-with-dev-null",
    ),
    # A redirect that the exemptions must not eat: a duplication that is a file name, and a /dev/null redirect that is
    # followed by another redirect.
    pytest.param(
        bash_payload("echo '{}' >&0001.json", cwd=f"/ws/{KEY_DIRECTORY}"),
        INSIDE_REDIRECT,
        id="working-directory-inside-then-a-duplication-that-is-a-file-name",
    ),
    pytest.param(
        bash_payload("echo '{}' >/dev/null>0001.json", cwd=f"/ws/{KEY_DIRECTORY}"),
        INSIDE_REDIRECT,
        id="working-directory-inside-then-dev-null-and-a-file",
    ),
    pytest.param(
        bash_payload("echo '{}' 2>/dev/null>0001.json", cwd=f"/ws/{KEY_DIRECTORY}"),
        INSIDE_REDIRECT,
        id="working-directory-inside-then-stderr-to-dev-null-and-a-file",
    ),
    pytest.param(
        bash_payload("ls 2>&1>0001.json", cwd=f"/ws/{KEY_DIRECTORY}"),
        INSIDE_REDIRECT,
        id="working-directory-inside-then-a-duplication-and-a-file",
    ),
    pytest.param(
        bash_payload("echo x >| 0001.json", cwd=f"/ws/{KEY_DIRECTORY}"),
        INSIDE_REDIRECT,
        id="working-directory-inside-then-clobber-a-file",
    ),
    pytest.param(
        bash_payload(f"cd {KEY_DIRECTORY} && echo '{{}}' >&0001.json"),
        INSIDE_REDIRECT,
        id="cd-into-a-key-directory-then-a-duplication-that-is-a-file-name",
    ),
    pytest.param(
        bash_payload(f"cd {RECORDS_DIR}; echo x >| 0001.json"),
        INSIDE_REDIRECT,
        id="cd-into-the-directory-then-clobber-a-file",
    ),
    pytest.param(bash_payload(f"echo x >| {RECORD}"), REDIRECT, id="clobber-redirect"),
    pytest.param(bash_payload(f"rm -f \\\n  {RECORD}"), VERB_ELSEWHERE, id="rm-with-the-path-on-a-continued-line"),
    pytest.param(
        bash_payload(f"cp a.json \\\n  {RECORD}"), "the command cp targets", id="cp-with-the-path-on-a-continued-line"
    ),
    pytest.param(bash_payload(f"echo x >\\\n{RECORD}"), REDIRECT, id="redirect-with-the-path-on-a-continued-line"),
    pytest.param(
        bash_payload("rm .devbench/verification-\\\nrecords/0001.json"),
        VERB_ELSEWHERE,
        id="a-name-split-by-a-continuation",
    ),
    pytest.param(
        bash_payload(padded(f"cat {LOG} # ", MAX_COMMAND_LENGTH + 1)),
        TOO_LONG,
        id="one-character-longer-than-the-bound-and-naming-the-directory",
    ),
]


@pytest.mark.parametrize(("payload", "reason"), DENIED_FOR_A_REASON)
def test_a_command_is_denied_for_the_check_its_reason_names(payload: dict[str, Any], reason: str) -> None:
    result = run_payload(payload)

    assert_denied(result)
    assert reason in result.stderr


# What stays allowed: one payload for each class of thing the guard must leave alone.
ALLOWED_PAYLOADS = [
    pytest.param(file_payload("Write", "/ws/repo/src/app.py"), id="write-a-source-file"),
    pytest.param(file_payload("Edit", "src/devbench/cli.py"), id="edit-a-relative-source-file"),
    pytest.param(file_payload("Write", "/ws/backlog/config/devbench.yaml"), id="write-to-backlog-config"),
    pytest.param(file_payload("Write", "/ws/backlog/notes.txt"), id="write-a-non-md-file-in-backlog"),
    pytest.param(file_payload("Write", "/ws/.devbench/report-cache/events.sqlite"), id="write-to-another-devbench-dir"),
    pytest.param(file_payload("Edit", "/ws/.devbench/verification-records-old/x"), id="a-directory-with-a-longer-name"),
    pytest.param(file_payload("Write", "/ws/.devbench/verification-records.txt"), id="a-file-with-a-longer-name"),
    pytest.param(file_payload("Write", "/ws/docs/verification-records.md"), id="a-document-that-names-the-records"),
    pytest.param(
        file_payload("Write", "/ws/docs/verification-records/notes.md"), id="a-directory-of-the-same-name-elsewhere"
    ),
    pytest.param(file_payload("Write", f"/ws/{RECORDS_DIR}../report-cache/x"), id="a-path-that-leaves-the-records"),
    pytest.param(file_payload("Write", ""), id="an-empty-file-path"),
    pytest.param(
        file_payload("Write", "/ws/docs/notes.md", content=f"the records live in {RECORDS_DIR}"),
        id="a-write-whose-content-names-the-records",
    ),
    pytest.param(
        file_payload("Edit", "/ws/docs/notes.md", old_string="a", new_string=f"rm {RECORD}"),
        id="an-edit-whose-text-names-the-records",
    ),
    pytest.param(bash_payload("ls -la"), id="ls"),
    pytest.param(bash_payload("git status --short"), id="git-status"),
    pytest.param(bash_payload("uv run devbench read-unit EX-F1-S1-T1"), id="a-devbench-command"),
    pytest.param(bash_payload("echo x > /tmp/out.txt"), id="a-redirect-elsewhere"),
    pytest.param(bash_payload("rm -rf /tmp/build"), id="rm-elsewhere"),
    pytest.param(bash_payload("echo x > .devbench/orchestrator.pid"), id="a-write-to-another-devbench-file"),
    pytest.param(bash_payload("touch .devbench/other/marker"), id="touch-in-another-devbench-dir"),
    pytest.param(bash_payload(f"cat {LOG}"), id="cat-a-log"),
    pytest.param(bash_payload(f"tail -n 50 {LOG}"), id="tail-a-log"),
    pytest.param(bash_payload(f"head -n 5 {RECORD}"), id="head-a-record"),
    pytest.param(bash_payload(f"ls {RECORDS_DIR}0123456789ab"), id="ls-a-key-directory"),
    pytest.param(bash_payload(f"grep -r fail {RECORDS_DIR}"), id="grep-the-records"),
    pytest.param(bash_payload(f"wc -l {LOG}"), id="wc-a-log"),
    pytest.param(bash_payload(f"cat {LOG} > /tmp/copy.log"), id="a-read-with-a-redirect-elsewhere"),
    pytest.param(bash_payload(f"rm /tmp/x | cat {RECORD}"), id="a-verb-elsewhere-piped-into-a-read"),
    pytest.param(bash_payload(f"touch /tmp/x; cat {RECORD}"), id="a-verb-elsewhere-then-a-read"),
    pytest.param(bash_payload(f"rm /tmp/x && cat {RECORD}"), id="a-verb-elsewhere-and-then-a-read"),
    pytest.param(bash_payload(f"grep -r fail > out.txt {RECORDS_DIR}"), id="a-redirect-elsewhere-then-the-name"),
    pytest.param(bash_payload(f"dd of=copy.log if={LOG}"), id="dd-to-a-file-elsewhere-from-a-log"),
    pytest.param(bash_payload(f"cd {KEY_DIRECTORY} && cat 0001.json"), id="cd-into-a-key-directory-then-cat"),
    pytest.param(
        bash_payload(f"cd {RECORDS_DIR}; ls -la; tail -n 5 x.log 2>/dev/null"), id="cd-into-the-directory-then-reads"
    ),
    pytest.param(
        bash_payload("cat 0001.json 2>&1", cwd=f"/ws/{KEY_DIRECTORY}"), id="working-directory-inside-then-a-read"
    ),
    pytest.param(
        bash_payload("ls > /dev/null", cwd=f"/ws/{KEY_DIRECTORY}"), id="working-directory-inside-then-dev-null"
    ),
    pytest.param(
        bash_payload("ls >| /dev/null", cwd=f"/ws/{KEY_DIRECTORY}"),
        id="working-directory-inside-then-clobber-to-dev-null",
    ),
    pytest.param(
        bash_payload("ls &> /dev/null", cwd=f"/ws/{KEY_DIRECTORY}"),
        id="working-directory-inside-then-both-streams-to-dev-null",
    ),
    pytest.param(
        bash_payload("ls >> /dev/null", cwd=f"/ws/{KEY_DIRECTORY}"),
        id="working-directory-inside-then-append-to-dev-null",
    ),
    pytest.param(
        bash_payload("ls 2>&-", cwd=f"/ws/{KEY_DIRECTORY}"), id="working-directory-inside-then-closing-a-descriptor"
    ),
    pytest.param(
        bash_payload("ls >/dev/null>/dev/null", cwd=f"/ws/{KEY_DIRECTORY}"),
        id="working-directory-inside-then-two-redirects-to-dev-null",
    ),
    pytest.param(
        bash_payload("ls 2>&1>/dev/null", cwd=f"/ws/{KEY_DIRECTORY}"),
        id="working-directory-inside-then-a-duplication-and-dev-null",
    ),
    pytest.param(bash_payload("rm old.md", cwd="/ws/docs"), id="working-directory-outside-then-rm"),
    pytest.param(bash_payload("rm x", cwd=5), id="a-working-directory-that-is-not-a-string"),
    pytest.param(bash_payload("rm x", cwd=[f"/ws/{RECORDS_DIR}"]), id="a-working-directory-that-is-a-list"),
    pytest.param(bash_payload("cd docs && rm old.md"), id="cd-elsewhere-then-rm"),
    pytest.param(bash_payload("cd .devbench/other && rm y"), id="cd-into-another-devbench-directory-then-rm"),
    pytest.param(
        bash_payload(padded("echo ", MAX_COMMAND_LENGTH)), id="a-command-at-the-bound-that-does-not-name-the-directory"
    ),
    pytest.param(
        bash_payload(f"echo {'x' * (MAX_COMMAND_LENGTH * 3)}"),
        id="a-command-over-the-bound-that-does-not-name-the-directory",
    ),
    pytest.param(
        bash_payload(padded(f"cat {LOG} # ", MAX_COMMAND_LENGTH)),
        id="a-command-at-the-bound-that-names-the-directory",
    ),
    pytest.param(bash_payload(f'git commit -m "describe {RECORDS_DIR} in the docs"'), id="a-commit-message-naming-it"),
    pytest.param(bash_payload(f'git commit -m "touch {RECORDS_DIR} less often"'), id="a-commit-message-with-a-verb"),
    pytest.param(bash_payload(f'echo "rm {RECORD}"'), id="echo-of-a-command"),
    pytest.param(bash_payload(""), id="an-empty-command"),
    pytest.param({"tool_name": "Bash", "tool_input": {}}, id="a-bash-call-without-a-command"),
    pytest.param({"tool_name": "Write"}, id="a-call-without-tool-input"),
    pytest.param({"tool_name": "Write", "tool_input": {}}, id="a-write-without-a-path"),
    pytest.param({"tool_name": "Read", "tool_input": {"file_path": RECORD}}, id="an-unknown-tool-name"),
    pytest.param({"tool_input": {"file_path": RECORD}}, id="no-tool-name"),
    pytest.param({}, id="an-empty-object"),
]


@pytest.mark.parametrize("payload", ALLOWED_PAYLOADS)
def test_a_payload_that_does_not_write_the_records_is_allowed_with_no_output(payload: dict[str, Any]) -> None:
    assert_allowed(run_payload(payload))


@pytest.mark.parametrize("stdin", ["", "not json", '{"tool_name": "Write", "tool_input": ', "[]", "null"])
def test_input_that_is_not_a_hook_payload_is_allowed_with_no_output(stdin: str) -> None:
    assert_allowed(run_hook(stdin))


@pytest.mark.parametrize("fragment", MESSAGE_FRAGMENTS.values(), ids=MESSAGE_FRAGMENTS.keys())
@pytest.mark.parametrize(
    "payload",
    [file_payload("Write", RECORD), file_payload("Edit", RECORD), bash_payload(f"rm {RECORD}")],
    ids=["write", "edit", "bash"],
)
def test_the_block_message_holds_each_fragment(payload: dict[str, Any], fragment: str) -> None:
    result = run_payload(payload)

    assert result.returncode == 2
    assert fragment in result.stderr


@pytest.mark.parametrize(
    "payload", [file_payload("Write", RECORD), bash_payload(f"rm {RECORD}")], ids=["write-path", "bash-command"]
)
@pytest.mark.parametrize(
    "extra_env",
    [
        {"DEVBENCH_AGENT_ROLE": "orchestrator"},
        {"DEVBENCH_AGENT_ROLE": "executor"},
        {"DEVBENCH_ALLOW_VERIFICATION_EDIT": "1"},
        {"DEVBENCH_ALLOW_BACKLOG_EDIT": "1", "DEVBENCH_ALLOW_REVIEW_SUPERVISOR_MUTATIONS": "1"},
    ],
    ids=["orchestrator-role", "executor-role", "an-override-variable", "the-other-guards-overrides"],
)
def test_no_role_and_no_variable_lifts_the_block(payload: dict[str, Any], extra_env: dict[str, str]) -> None:
    assert_denied(run_payload(payload, extra_env))


def test_the_script_reads_no_role_and_no_override_variable() -> None:
    assert "DEVBENCH_" not in SCRIPT_PATH.read_text(encoding="utf-8")


def test_the_script_exists_and_can_be_run() -> None:
    assert SCRIPT_PATH.is_file()
    assert os.access(SCRIPT_PATH, os.X_OK)


def test_the_script_parses() -> None:
    result = subprocess.run(["bash", "-n", str(SCRIPT_PATH)], capture_output=True, text=True, check=False)

    assert (result.returncode, result.stderr) == (0, "")


@pytest.mark.parametrize("construct", BASH_4_CONSTRUCTS)
def test_the_script_holds_no_construct_that_bash_3_2_lacks(construct: str) -> None:
    assert re.search(construct, SCRIPT_PATH.read_text(encoding="utf-8")) is None


def test_the_script_holds_the_directory_the_clause_and_the_bound_this_file_pins() -> None:
    text = SCRIPT_PATH.read_text(encoding="utf-8")

    assert RECORDS_DIR in text
    assert VERIFICATION_AUDIT_CLAUSE in text
    assert f"MAX_COMMAND_LENGTH={MAX_COMMAND_LENGTH}\n" in text


@pytest.mark.parametrize("fragment", HEADER_FRAGMENTS.values(), ids=HEADER_FRAGMENTS.keys())
def test_the_header_says_what_the_guard_does_when_it_cannot_read_and_holds_the_clause(fragment: str) -> None:
    header = " ".join(
        line.removeprefix("#").strip()
        for line in itertools.takewhile(lambda line: line.startswith("#"), SCRIPT_PATH.read_text().splitlines()[1:])
    )

    assert fragment in header
