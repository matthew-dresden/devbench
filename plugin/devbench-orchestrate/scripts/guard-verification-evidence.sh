#!/usr/bin/env bash
# guard-verification-evidence.sh -- PreToolUse hook: deny the Write and Edit tools, and write-shaped Bash commands,
# that target the directory of verification records, .devbench/verification-records/.
#
# Receives JSON on stdin (Claude Code PreToolUse contract):
#   { "tool_name": "Write"|"Edit", "tool_input": { "file_path": "..." } }
#   { "tool_name": "Bash", "tool_input": { "command": "..." } }
#
# Write and Edit: blocked when the normalised file_path lies in the records directory. The path is normalised with
# python3 os.path.normpath (the raw path is tested when python3 is missing), and compared without regard to case,
# because the default macOS file system does not distinguish it. Only file_path is tested, never the content.
#
# Bash: blocked when the command names verification-records and is write-shaped: a >, >> or >| redirect to it, or tee,
# rm, mv, cp, ln, install, touch, chmod, truncate, dd of=, sed -i or perl -i with an argument that names it. A line
# continuation (a backslash and a newline) is removed first, as the shell does. A command that runs inside the
# directory (after a cd or pushd that names it, or from a payload cwd in it) is blocked for any write-shaped verb or
# redirect, except a redirect to /dev/null and a descriptor duplication such as 2>&1. A command longer than
# MAX_COMMAND_LENGTH characters that names the directory or runs inside it is blocked unread, because the matching cost
# grows with the length. Reads (cat, tail, head, ls, grep, wc) stay allowed so that a judge can open a log. The text of
# a command is read, not what it would do: a command that writes through a wrapper, an interpreter, a shell variable or
# a name built at run time is not recognised, and docs/verification.md lists the measured classes.
#
# Fails open: input that is not a hook payload, an empty path or command, or a tool other than Write, Edit and Bash
# exits 0 with no output. Without jq the shared hook library reads the payload with sed and the guard still blocks;
# without python3 the path is tested as given, so a `..` or `//` segment is then not normalised. No role and no
# environment variable lifts a block.
#
# A record is audit evidence, not tamper-proof: see docs/verification.md.
#
# Exit 0  -> allowed (Claude proceeds)
# Exit 2  -> blocked (stderr becomes Claude's feedback)

set -euo pipefail

# Prefer system /usr/bin python3 over asdf shims, as guard-work-unit-write.sh does.
PATH="/usr/bin:$PATH"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_hook_lib.sh
. "$SCRIPT_DIR/_hook_lib.sh"

RECORDS_DIR='.devbench/verification-records/'
RECORDS_NAME=${RECORDS_DIR%/}
RECORDS_NAME=${RECORDS_NAME##*/}
MAX_COMMAND_LENGTH=65536

block_with() {
  {
    printf 'guard-verification-evidence: BLOCKED -- %s targets %s\n' "$1" "$RECORDS_DIR"
    printf 'Reason: that directory holds the records written by `devbench run-verification` and `devbench run-tests`.\n'
    printf 'A record is audit evidence, not tamper-proof: see docs/verification.md.\n'
    printf 'A file that only mentions the name is changed with the Edit or Write tool on that file, not with a command that names the directory.\n'
    printf 'A corrupt record is repaired by the operator in a terminal outside the agent session.\n'
    printf 'There is no override: no role and no environment variable lifts this block.\n'
  } >&2
  exit 2
}

INPUT=$(cat)
TOOL_NAME=$(extract_field "$INPUT" "tool_name")

case "$TOOL_NAME" in
  Write | Edit)
    FILE_PATH=$(extract_file_path "$INPUT")
    decode_json_escapes FILE_PATH
    if [[ -z "$FILE_PATH" ]]; then
      exit 0
    fi
    NORMALISED=$(python3 -c 'import os, sys; print(os.path.normpath(sys.argv[1]))' "$FILE_PATH" 2>/dev/null || true)
    if [[ -z "$NORMALISED" ]]; then
      NORMALISED="$FILE_PATH"
    fi
    # The slash that is appended makes the directory itself, with or without a trailing slash, a match.
    LOWER=$(printf '%s/' "$NORMALISED" | tr '[:upper:]' '[:lower:]')
    if [[ "$LOWER" == *"$RECORDS_DIR"* ]]; then
      block_with "the $TOOL_NAME tool"
    fi
    ;;
  Bash)
    COMMAND=$(extract_command "$INPUT")
    decode_json_escapes COMMAND
    CONTINUATION=$'\\\n'
    LOWER=$(printf '%s' "$COMMAND" | tr '[:upper:]' '[:lower:]')
    # The shell joins a line that ends in a backslash to the next one, with nothing between them.
    LOWER=${LOWER//"$CONTINUATION"/}

    # Inside the directory: the payload's working directory lies in it (a value that is not a string cannot).
    INSIDE=false
    CWD=$(extract_field "$INPUT" "cwd")
    decode_json_escapes CWD
    CWD=$(printf '%s/' "$CWD" | tr '[:upper:]' '[:lower:]')
    case "$CWD" in
      '['* | '{'*) ;;
      *"$RECORDS_DIR"*) INSIDE=true ;;
    esac
    NAMES_THE_DIRECTORY=false
    case "$LOWER" in
      *"$RECORDS_NAME"*) NAMES_THE_DIRECTORY=true ;;
    esac
    if [[ "$INSIDE" != true && "$NAMES_THE_DIRECTORY" != true ]]; then
      exit 0
    fi
    if ((${#LOWER} > MAX_COMMAND_LENGTH)); then
      block_with "a command of more than $MAX_COMMAND_LENGTH characters"
    fi

    # A command word starts a line or follows ; & | ` or (, with an optional directory in front of it.
    COMMAND_START='(^|[;&|`(])[[:space:]]*([^[:space:]|;&]*/)?'
    # What follows the word, up to the end of this command, and a token that names the directory.
    ARGUMENTS='[^|;&]*'
    TOKEN='[^|;&[:space:]]*'

    # A here-string, not a pipe: with pipefail, grep -q ending the pipe early would make a match look like none.
    # Inside the directory, or after a cd or pushd that names it, the arguments need not name it: the verb is enough.
    if grep -qE "${COMMAND_START}(cd|pushd)[[:space:]]+${ARGUMENTS}${RECORDS_NAME}" <<<"$LOWER"; then
      INSIDE=true
    fi
    if [[ "$INSIDE" == true ]]; then
      WHERE=', run from inside the directory,'
      VERB_TAIL='([[:space:]]|$)'
      DD_TAIL='of='
      FLAG_TAIL=''
    else
      WHERE=''
      VERB_TAIL="[[:space:]]+${ARGUMENTS}${RECORDS_NAME}"
      DD_TAIL="of=${TOKEN}${RECORDS_NAME}"
      FLAG_TAIL="${ARGUMENTS}${RECORDS_NAME}"
    fi

    for WRITER in tee rm mv cp ln install touch chmod truncate; do
      if grep -qE "${COMMAND_START}${WRITER}${VERB_TAIL}" <<<"$LOWER"; then
        block_with "the command $WRITER$WHERE"
      fi
    done
    if grep -qE "${COMMAND_START}dd[[:space:]]+([^|;&]*[[:space:]])?${DD_TAIL}" <<<"$LOWER"; then
      block_with "the command dd of=$WHERE"
    fi
    if grep -qE "${COMMAND_START}sed[[:space:]]+([^|;&]*[[:space:]])?(-[a-z0-9]*i|--in-place)${FLAG_TAIL}" <<<"$LOWER"; then
      block_with "the command sed -i$WHERE"
    fi
    if grep -qE "${COMMAND_START}perl[[:space:]]+([^|;&]*[[:space:]])?-[a-z0-9]*i${FLAG_TAIL}" <<<"$LOWER"; then
      block_with "the command perl -i$WHERE"
    fi
    if [[ "$INSIDE" == true ]]; then
      # Inside the directory any redirect is a write, but a descriptor duplication and /dev/null are not. Each exemption
      # puts back the character that ends it, and /dev/null is removed twice so that two in a row both go.
      REDIRECTS=$(sed -E -e 's/>&([0-9]+|-)($|[^[:alnum:]_.-])/\2/g' -e 's#>>?[|]?[[:space:]]*/dev/null($|[^[:alnum:]_.-])#\1#g' -e 's#>>?[|]?[[:space:]]*/dev/null($|[^[:alnum:]_.-])#\1#g' <<<"$LOWER")
      if grep -q '>' <<<"$REDIRECTS"; then
        block_with "an output redirect$WHERE"
      fi
    elif grep -qE ">[|]?[[:space:]]*${TOKEN}${RECORDS_NAME}" <<<"$LOWER"; then
      block_with "an output redirect"
    fi
    ;;
esac

exit 0
