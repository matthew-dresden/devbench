#!/usr/bin/env bash
# guard-work-unit-write.sh -- PreToolUse hook: block Write/Edit to work unit .md files.
#
# Receives JSON on stdin with structure:
#   { "tool_name": "Write"|"Edit", "tool_input": { "file_path": "...", "content": "..." } }
#
# Blocks writes to files matching backlog/**/*.md (work unit files), and
# blocks raw Edit/Write to BACKLOG.md itself (db-303, spec 4.A, FR-16).
# Allows:
#   - Files outside backlog/
#   - backlog/config/AGENT-INSTRUCTIONS.md and other non-.md files in backlog/
#   - Non-.md files anywhere under backlog/
#
# Scope of "backlog/": when DEVBENCH_WORKSPACE_ROOT names a workspace (it is
# set and holds more than slashes), the work-unit tree, for an absolute target,
# is that workspace's own <root>/backlog/ directory and nothing else. For an
# absolute target the index is BACKLOG.md at the workspace root or under that
# directory. A target repository checked out anywhere else is never work-unit
# space, even when its path contains a directory that happens to be named
# "backlog" (for example a workspace root that is itself called "backlog", or a
# repo with its own backlog/ folder). The root is accepted as given and in its
# symlink-resolved form, and trailing slashes on it are ignored. The target
# path is matched in its normalised form (python3 os.path.normpath, which
# collapses "..", "." and doubled slashes, two leading slashes being read as
# one), so such a spelling is judged by the path it names once they are
# collapsed; without python3 the path is matched as given. Symlinks in the
# target are not resolved. A relative path is not resolved against the
# workspace: after normalisation it is a work unit when it is a .md file under
# a leading "backlog/" (not "backlog/config/") and the index when it is
# BACKLOG.md, whichever workspace root is set.
#
# When DEVBENCH_WORKSPACE_ROOT is unset, empty or only slashes, the hook cannot
# know the workspace, so it matches any path component named backlog, as it
# always did.
#
# BACKLOG.md is the top-level tracking index. It is normally written only
# by managed verbs (devbench remove/set-status/decline/mark-done/...), which
# go through Python I/O -- not the Edit/Write tools -- so they are never
# subject to this hook. A raw Edit/Write to BACKLOG.md bypasses the
# flock(BACKLOG.lock), the Status-Summary rollup, and the audit trail, so it
# is blocked here unless the operator sets DEVBENCH_ALLOW_BACKLOG_EDIT=1
# (modeled on DEVBENCH_ALLOW_DESTRUCTIVE_GIT=1) for a one-off hand-repair.
#
# For Write/Edit calls targeting backlog/**/*.md, also validates content:
#   Rule 10: rejects content containing an em-dash (U+2014).
#   Rule 11: rejects content whose Changes Manifest table rows or Source: lines
#            are prefixed with a known checkout_directory from devbench.yaml.
#
# Work unit .md files are managed exclusively by the orchestrate skill.
# Executor agents must not modify them directly.
#
# Exit 0  -> operation is allowed (Claude proceeds)
# Exit 2  -> operation is blocked (stderr becomes Claude's feedback)

set -euo pipefail

# Prefer system /usr/bin python3 over asdf shims. asdf shims fail with exit 126
# when the caller's cwd does not declare a `python` entry in `.tool-versions`,
# which is true for every test fixture using a tmp_path workspace and for any
# operator running this hook from a directory without an asdf python pin. The
# old behaviour silently swallowed the asdf exit, leaving CONTENT empty and
# bypassing rules 10 + 11 -- a real-bug source. Fix: prepend /usr/bin so the
# system python3 (always present on Linux dev containers / CI) wins resolution.
PATH="/usr/bin:$PATH"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_hook_lib.sh
. "$SCRIPT_DIR/_hook_lib.sh"

INPUT=$(cat)
FILE_PATH=$(extract_file_path "$INPUT")
decode_json_escapes FILE_PATH

if [[ -z "$FILE_PATH" ]]; then
  exit 0
fi

# Workspace roots this hook is scoped to: the logical DEVBENCH_WORKSPACE_ROOT
# without its trailing slashes and, when different, its physical
# (symlink-resolved) form, so a workspace reached through a symlink is still
# recognised. Empty when the variable is unset, is empty or holds only slashes,
# which selects the legacy matching below.
WORKSPACE_ROOTS=()
if [[ -n "${DEVBENCH_WORKSPACE_ROOT:-}" ]]; then
  _ws_logical="$DEVBENCH_WORKSPACE_ROOT"
  while [[ "$_ws_logical" == */ ]]; do
    _ws_logical="${_ws_logical%/}"
  done
  if [[ -n "$_ws_logical" ]]; then
    WORKSPACE_ROOTS+=("$_ws_logical")
    _ws_physical=$(cd "$_ws_logical" 2>/dev/null && pwd -P || true)
    if [[ -n "$_ws_physical" && "$_ws_physical" != "$_ws_logical" ]]; then
      WORKSPACE_ROOTS+=("$_ws_physical")
    fi
  fi
fi

# The path the predicates below test. With a workspace root it is the target in
# its lexically normalised form (python3 os.path.normpath), so for an absolute
# path a "..", "." or doubled-slash spelling cannot step around the anchored
# patterns; the path as given is used when python3 yields nothing. Every
# message that names the path names it as given.
MATCH_PATH="$FILE_PATH"
if [[ ${#WORKSPACE_ROOTS[@]} -gt 0 ]]; then
  _normalised=$(python3 -c 'import os, sys; print(os.path.normpath(sys.argv[1]))' "$FILE_PATH" 2>/dev/null || true)
  # normpath keeps exactly two leading slashes, which name the same file as one.
  if [[ "$_normalised" == //* ]]; then
    _normalised="${_normalised#/}"
  fi
  if [[ -n "$_normalised" ]]; then
    MATCH_PATH="$_normalised"
  fi
fi

# _path_in_workspace <path> <glob>: succeed when <path> matches <root>/<glob>
# for any workspace root. The root is quoted so its characters are literal; the
# glob is deliberately unquoted so it is a pattern. Only called when
# WORKSPACE_ROOTS is non-empty.
_path_in_workspace() {
  local root
  for root in "${WORKSPACE_ROOTS[@]}"; do
    case "$1" in
      "$root"/$2) return 0 ;;
    esac
  done
  return 1
}

# _is_backlog_index <path>: the BACKLOG.md tracking index.
_is_backlog_index() {
  if [[ ${#WORKSPACE_ROOTS[@]} -eq 0 ]]; then
    [[ "$1" == "BACKLOG.md" || "$1" == */BACKLOG.md ]]
    return
  fi
  [[ "$1" == "BACKLOG.md" ]] \
    || _path_in_workspace "$1" "BACKLOG.md" \
    || _path_in_workspace "$1" "backlog/BACKLOG.md" \
    || _path_in_workspace "$1" "backlog/*/BACKLOG.md"
}

# _is_backlog_config <path>: configuration files under backlog/config/.
_is_backlog_config() {
  if [[ ${#WORKSPACE_ROOTS[@]} -eq 0 ]]; then
    [[ "$1" == */backlog/config/* || "$1" == backlog/config/* ]]
    return
  fi
  [[ "$1" == backlog/config/* ]] || _path_in_workspace "$1" "backlog/config/*"
}

# _is_work_unit_path <path>: a work unit .md file under the backlog/ tree.
_is_work_unit_path() {
  if [[ ${#WORKSPACE_ROOTS[@]} -eq 0 ]]; then
    [[ "$1" == */backlog/*.md || "$1" == backlog/*.md ]]
    return
  fi
  [[ "$1" == backlog/*.md ]] || _path_in_workspace "$1" "backlog/*.md"
}

# BACKLOG.md as scoped above (db-303, spec 4.A, FR-16): block a raw Edit/Write
# unless the operator opts in with DEVBENCH_ALLOW_BACKLOG_EDIT=1. Managed
# verbs (devbench remove/set-status/decline/mark-done/...) write BACKLOG.md
# via Python I/O, not the Edit/Write tools, so they never reach this hook.
if _is_backlog_index "$MATCH_PATH"; then
  if [[ "${DEVBENCH_ALLOW_BACKLOG_EDIT:-0}" == "1" ]]; then
    printf 'guard-backlog: ALLOWED via DEVBENCH_ALLOW_BACKLOG_EDIT=1: %s\n' "$FILE_PATH" >&2
    exit 0
  fi
  echo "guard-backlog: blocked Edit/Write to BACKLOG.md. Use a managed verb (devbench remove/set-status/decline/...) so the flock, Status-Summary rollup, and audit trail are preserved. Operator override: set DEVBENCH_ALLOW_BACKLOG_EDIT=1 to hand-repair." >&2
  exit 2
fi

# Allow writes to files inside backlog/config/ -- these are configuration artifacts,
# not work unit files. Config files are managed by the workspace setup.
if _is_backlog_config "$MATCH_PATH"; then
  exit 0
fi

# Block writes to .md files under backlog/ -- these are work unit files.
# Work unit files are managed exclusively by the orchestrate skill.
if _is_work_unit_path "$MATCH_PATH"; then
  # Extract the proposed content from the tool input for content validation.
  CONTENT=$(printf '%s' "$INPUT" | python3 -c "
import sys, json
d = json.load(sys.stdin)
print(d.get('tool_input', {}).get('content', ''))
" 2>/dev/null || true)

  # Rule 10: reject content containing an em-dash (U+2014).
  if [[ -n "$CONTENT" ]]; then
    EM_DASH_LINE=$(printf '%s' "$CONTENT" | grep -n $'—' | head -n 1 || true)
    if [[ -n "$EM_DASH_LINE" ]]; then
      LINE_NUM="${EM_DASH_LINE%%:*}"
      echo "guard-work-unit-write: rule 10: em-dash detected at line ${LINE_NUM} in proposed content for ${FILE_PATH}" >&2
      echo "Fix: replace em-dash (U+2014) with '--' (double hyphen) -- validate-backlog rule 10 rejects em-dashes in work-unit files." >&2
      exit 2
    fi
  fi

  # Rule 11: reject content whose Manifest table rows or Source: lines are prefixed
  # with a known checkout_directory from devbench.yaml.
  if [[ -n "$CONTENT" ]] && [[ -n "${DEVBENCH_WORKSPACE_ROOT:-}" ]]; then
    YAML_PATH="${DEVBENCH_WORKSPACE_ROOT}/backlog/config/devbench.yaml"
    if [[ -f "$YAML_PATH" ]]; then
      # Fail loudly (exit 2 = block, with the fix on stderr) when the resolved
      # python3 cannot import PyYAML. Without this check the heredoc below dies
      # on `import yaml` with a traceback and exit 1, which Claude Code treats
      # as a non-blocking hook error -- Rule 11 is then silently skipped.
      # `make -C <devbench> install` (scripts/install-hook-deps.sh) provisions
      # PyYAML for exactly this interpreter.
      if ! python3 -c 'import yaml' >/dev/null 2>&1; then
        echo "guard-work-unit-write: rule 11 needs PyYAML for $(command -v python3), which cannot 'import yaml'." >&2
        echo "Fix: run 'make -C <devbench-checkout> install' (or: $(command -v python3) -m pip install --user pyyaml), then retry the write." >&2
        exit 2
      fi
      CHECKOUT_DIRS=$(python3 - "$YAML_PATH" <<'PYEOF'
import sys, yaml
try:
    with open(sys.argv[1]) as f:
        cfg = yaml.safe_load(f) or {}
    repos = cfg.get('repos') or {}
    dirs = []
    for repo_data in repos.values():
        if isinstance(repo_data, dict):
            cd = repo_data.get('checkout_directory')
            if cd:
                dirs.append(cd)
    print('\n'.join(dirs))
except Exception:
    pass
PYEOF
      )
      for CHECKOUT_DIR in $CHECKOUT_DIRS; do
        # Match Manifest table rows (| `checkout_dir/...` |) or Source: lines.
        RULE11_LINE=$(printf '%s' "$CONTENT" | grep -n -E "^[[:space:]]*\|[[:space:]]*\`?${CHECKOUT_DIR}/" | head -n 1 || true)
        if [[ -z "$RULE11_LINE" ]]; then
          RULE11_LINE=$(printf '%s' "$CONTENT" | grep -n -E "Source:.*${CHECKOUT_DIR}/" | head -n 1 || true)
        fi
        if [[ -n "$RULE11_LINE" ]]; then
          LINE_NUM="${RULE11_LINE%%:*}"
          echo "guard-work-unit-write: rule 11: checkout_directory prefix '${CHECKOUT_DIR}/' on line ${LINE_NUM} in proposed content for ${FILE_PATH}" >&2
          echo "Fix: paths in the Changes Manifest must be repo-relative -- remove the '${CHECKOUT_DIR}/' prefix. validate-backlog rule 11 rejects checkout_directory-prefixed paths." >&2
          exit 2
        fi
      done
    fi
  fi

  # Issue #160: orchestrator-tier callers (DEVBENCH_AGENT_ROLE=orchestrator)
  # are allowed to perform corrective edits on work-unit .md files (the
  # rule-10 + rule-11 content checks above already fired and passed; this
  # final block-or-allow gate is what differentiates the two tiers).
  # Executor-tier callers (DEVBENCH_AGENT_ROLE=executor) and missing-role
  # callers default to BLOCK so the hook's original safety guarantee --
  # executors must not modify work-unit files directly -- holds.
  CALLER_ROLE=$(_resolve_caller_role)
  if [[ "$CALLER_ROLE" == "orchestrator" ]]; then
    # ALLOW: content rules above already passed; orchestrator may proceed.
    exit 0
  fi

  echo "guard-work-unit-write: blocked write to work unit file: ${FILE_PATH}" >&2
  echo "Fix: work unit .md files under backlog/ are managed exclusively by the orchestrate skill." >&2
  echo "Executors must not modify work unit files directly." >&2
  echo "(Issue #160: set DEVBENCH_AGENT_ROLE=orchestrator in the calling env to bypass for orchestrator-tier corrective edits.)" >&2
  exit 2
fi

exit 0
