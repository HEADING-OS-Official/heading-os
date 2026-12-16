#!/usr/bin/env bash
#
# yard-bootstrap.sh — provisions a YARD, and proves the engine's guards can fire
# in it before any agent starts.
#
# Runs automatically on Herdr's `worktree.created` event. Also runnable by hand:
#
#   cd <yard> && FORCE_BOOTSTRAP=1 HERDR_PLUGIN_EVENT_JSON='{"worktree":{"path":"'"$PWD"'"}}' \
#     bash scripts/herdr/heading-os-yard/yard-bootstrap.sh
#   cd <yard> && HERDR_PLUGIN_EVENT_JSON='{"worktree":{"path":"'"$PWD"'"}}' \
#     bash scripts/herdr/heading-os-yard/yard-bootstrap.sh --doctor-only
#
# `--doctor-only` needs the event JSON by hand too: without it the script
# refuses at step 0, because it never takes the worktree from `$PWD`.
#
# THE ORDER OF THE STEPS IS LOAD-BEARING. Each one is where it is because of a
# measurement, and moving it re-opens a defect that has already been paid for:
#
#   * `.venv` DOES NOT EXIST in a fresh worktree (gitignored). MEASURED
#     2026-09-03. So the status file is written with `printf` and nothing calls
#     `.venv/bin/python` before `uv sync` at step 4. A draft called it at step 1
#     and failed on the first line of every YARD, always.
#   * `jq` IS NOT INSTALLED on this machine. MEASURED 2026-09-03. The event JSON
#     is parsed with the system `python3` (3.12.3, standard library only). A
#     draft used `jq` under `command -v jq`, so on this machine the condition was
#     simply false and the script silently fell back to `$PWD` -- a directory it
#     did not choose.
#   * STATUS_FILE is made ABSOLUTE only after `cd` into the worktree. A relative
#     path resolves against the plugin runner's working directory, which is
#     unknown; a draft's own diagram showed the file landing in HELM. Worse, the
#     idempotency check reads the same relative path, so one stale `status: ok`
#     in HELM would make every future bootstrap exit 0 and provision nothing.
#   * ONE trap. A draft installed `trap cleanup EXIT INT TERM` at step 10 over
#     `trap write_status ERR INT TERM` from step 1, so an interrupt during the
#     probe removed the decoy and left the status at `in_progress` forever.
#   * Every refusal calls `fail`. An explicit `exit 1` inside `if ! ...` does not
#     run an ERR trap, so the two most likely failure points would have recorded
#     nothing at all.
#   * `$PWD` IS NEVER A FALLBACK. If the event does not say where the worktree
#     is, this stops. A directory nobody chose is the failure shape this whole
#     design exists to remove.
#
set -uo pipefail

# HOS-598 review round 7 (I9): this script's own directory, resolved before the `cd` into the worktree
# below. Herdr runs `bash yard-bootstrap.sh` from the plugin directory, so BASH_SOURCE is relative and
# names a path inside the yard once the cd has run (yard-teardown.sh resolves it first for the same reason).
BOOTSTRAP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)" || BOOTSTRAP_DIR=""

HERDR="${HERDR_BIN_PATH:-herdr}"

# HERDR-CORE. `scripts/yard.py create` runs this script itself under herdr-core
# (`hc`), which has no plugin events, panes, badges or toasts, and says so with
# HEADING_OS_YARD_BACKEND=core. Then every "$HERDR" call below is skipped with
# one log line per kind, and the last step starts the agent in an `hc` terminal
# named after the branch. With the variable unset every line runs as before.
CORE=0
[ "${HEADING_OS_YARD_BACKEND:-}" = core ] && CORE=1
CORE_SKIPPED=" "
core_skip() {       # core_skip <what>: true under core, logging <what> once
  [ "$CORE" -eq 1 ] || return 1
  case "$CORE_SKIPPED" in
    *" $1 "*) ;;
    *) CORE_SKIPPED="$CORE_SKIPPED$1 "
       printf '[YARD] %s\n' "herdr-core: $1 skipped" >&2 ;;
  esac
  return 0
}

# THE SWITCHES HAVE TO LIVE SOMEWHERE THE OPERATOR CAN REACH.
#
# An event hook inherits the herdr SERVER's environment, not the shell the
# operator typed in. So `HEADING_OS_AUTOSTART=0 herdr worktree create ...` sets
# nothing, and until 2026-09-03 the off switch for the autostart below did not
# effectively exist. The documented channel is this plugin's own config
# directory; `herdr plugin config-dir heading-os.yard` prints the path.
#
# PARSED, never sourced. `. "$file"` executes whatever is in it, which is the
# shell's `eval` and is forbidden here. Only the two names this script actually
# honours are read, so a stray line in that file cannot reach the environment.
PLUGIN_ENV=""
if ! core_skip "plugin config-dir"; then
  PLUGIN_ENV="$("$HERDR" plugin config-dir heading-os.yard 2>/dev/null)/.env"
fi
if [ -n "$PLUGIN_ENV" ] && [ -f "$PLUGIN_ENV" ]; then
  while IFS='=' read -r key value; do
    case "$key" in
      HEADING_OS_AUTOSTART|HEADING_OS_AGENT_CMD)
        value="${value%\"}"; value="${value#\"}"
        export "$key=$value"
        ;;
    esac
  done < "$PLUGIN_ENV"
fi

# `--dangerously-skip-permissions` is the DEFAULT here, on the operator's
# instruction of 2026-09-06: "whenever claude starts, no matter where or in which
# yard, let it always start with --dangerously-skip-permission".
#
# It is a default and not a hard-code, so `HEADING_OS_AGENT_CMD` still overrides
# it in full -- an operator who wants prompts back sets that name in the plugin's
# own `.env` and gets them, without editing this file.
#
# The flag is not the security boundary in a YARD and was never carrying that
# job. What confines a yard is the write guard in `.claude/hooks/_dispatch.py`
# plus `HEADING_OS_YARD=1` in the agent's environment, both of which run whatever
# this flag says. Prompting only decided whether a human was asked first, and in
# a yard that a human is not sitting at, the asking reached nobody: the agent
# stalled on a dialog with no reader, which is how a yard came to look alive with
# nothing happening in it.
#
# WHAT `HEADING_OS_AGENT_CMD` MAY NAME (HOS-434). Those walls are Claude Code
# PreToolUse hooks, so they hold `claude` and nothing else. At step 11,
# `scripts/utils/yard_agent_command.py` judges the command, and this script
# starts no agent unless it answers 0. The text may hold only plain characters
# (letters, digits, `_ . / = : @ + -`, spaces, `; & | ( ) { }`), because it is
# pasted into the quoted hint lines below. `claude` passes with only
# `--dangerously-skip-permissions` and `--continue`; `codex` passes only
# with exactly one `--sandbox read-only` and no flag that lifts or replaces it,
# because then its OS sandbox holds it; Kimi Code (`kimi`) is refused in every
# form, because it has no OS sandbox and so no read-only form exists (it
# reviews through scripts/kimi-consult.py instead); any other program is
# refused. MEASURED 2026-11-24: yards w146 and w147 ran Kimi and Codex through
# this variable, outside every wall.
AGENT_CMD="${HEADING_OS_AGENT_CMD:-claude --dangerously-skip-permissions}"
AUTOSTART="${HEADING_OS_AUTOSTART:-1}"
BOOTSTRAP_VERSION="5.0"

DOCTOR_ONLY=0
[ "${1:-}" = "--doctor-only" ] && DOCTOR_ONLY=1

log() { printf '[YARD] %s\n' "$*" >&2; }

# THE TOKEN IS NOT A SURFACE. `--title` IS.
#
# `hos=<state>` renders only where the operator listed `$hos` in
# `ui.sidebar.agents.rows`, and the default does not. MEASURED 2026-09-03: this
# machine's config has no `ui.sidebar` section at all, so every badge this
# script has ever written went into the API and was displayed by nothing.
#
# The pane TITLE needs no configuration and cannot be missed, so it carries the
# state now and the token stays beside it for anyone who has configured a row.
# Both are no-ops without a target pane, which is what makes `--doctor-only`
# and every by-hand run safe: no event, no pane, nothing written anywhere.
badge() {           # badge <state> <title>
  core_skip "pane report-metadata" && return 0
  [ -n "$PANE_ID" ] || return 0
  "$HERDR" pane report-metadata "$PANE_ID" --source heading-os.yard \
    --token "hos=$1" --title "$2" >/dev/null 2>&1 || true
}

# `notification.show` answers {"shown":bool,"reason":...}, and `reason` is one
# of shown | disabled | rate_limited | no_foreground_client | busy (from the
# protocol schema). We discarded that answer into /dev/null, which threw away
# the only field that says whether the operator was told anything at all.
#
# `ui.toast.delivery` DEFAULTS TO "off". This machine sets it to "herdr", which
# is why toasts work here and would not in a fresh clone. A failure nobody sees
# is the failure mode this whole script exists to remove, so when the toast does
# not land, say so on stderr where the plugin log keeps it.
notify() {          # notify <title> <body> [sound]
  local response reason
  local -a sound=()
  core_skip "notification show" && return 0
  [ -n "${3:-}" ] && sound=(--sound "$3")
  response="$("$HERDR" notification show "$1" --body "$2" ${sound[@]+"${sound[@]}"} 2>/dev/null)"
  reason="$(printf '%s' "$response" | python3 -c '
import json, sys
try:
    result = json.load(sys.stdin)["result"]
except (ValueError, KeyError, TypeError):
    print("unreadable"); raise SystemExit(0)
print("shown" if result.get("shown") else (result.get("reason") or "not shown"))
' 2>/dev/null || printf "unreadable")"
  [ "$reason" = "shown" ] || log "the operator was NOT shown this ($reason); ui.toast.delivery defaults to \"off\""
}

# ─────────────────────────────────────────────────────────────
# 0. Where were we called for?
# ─────────────────────────────────────────────────────────────
# THE IDENTIFIERS COME FROM THE EVENT AND FROM NOWHERE ELSE.
#
# These read `${HERDR_WORKSPACE_ID:-}` and `${HERDR_PANE_ID:-}` until
# 2026-09-03, and the JSON only filled them IF STILL EMPTY -- so an inherited
# value always won. Those two variables name the CALLER's workspace and the
# CALLER's FOCUSED pane (the schema field is `focused_pane_id`), not the target.
#
# The by-hand re-run this script's own header prescribes, and that
# the herdr README (now under `spec-docs` in the data repository) and
# `.claude/hooks/session-start.py` both prescribe,
# is typed in SOMEBODY ELSE'S pane. With the old code that run would
# `workspace rename` the caller's workspace to YARD/<branch> and then
# `pane run "<caller pane>" "exec claude"` -- replacing a live session with a
# fresh agent. With `--no-focus` the focused pane is HELM's, so the target was
# HELM even during an ordinary create.
#
# OBSERVED 2026-09-03, live: `herdr pane list --workspace w3Q` returned
# `"tokens":{"hos":"ok"}` on w3Q, whose label is HELM and whose
# `is_linked_worktree` is false. A badge this script writes, standing on a
# checkout that is not a worktree at all.
#
# So: empty here, filled from the event below, and every step that needs one is
# SKIPPED when the event did not supply it. Acting at the wrong address is worse
# than not acting.
WT_PATH=""; WS_ID=""; PANE_ID=""; BRANCH=""

# THE PAYLOAD SHAPE, MEASURED RATHER THAN GUESSED.
#
# This read `worktree.path` until 2026-09-03 and Herdr sends `data.worktree.path`
# -- one level deeper. Every YARD created the ordinary way therefore hit the
# refusal below, and MEASURED that day by catching the environment with a
# throwaway probe plugin outside the repository:
#
#   bootstrap exit 1, no status file written at all
#   "[YARD] STOP: the event did not say which worktree to provision"
#   no .venv, no .env, NO .claude/settings.local.json
#   remote push url still the engine's own public repository -- LIVE
#
# So a real YARD ran with the eleven PreToolUse walls unregistered and a working
# push url into a PUBLIC repository, and the only thing that said so was a
# plugin log nobody reads.
#
# The tests did not catch it because they fed the script a payload shape their
# own author had invented. A fixture derived from the code under test measures
# nothing. The real payload is now pinned as a file, in
# tests/fixtures/herdr-worktree-created-event.json, captured from a live event.
#
# BOTH documents are read, not one or the other. EVENT_JSON carries the path
# under `data`; CONTEXT_JSON carries `worktree.checkout_path` and
# `workspace_cwd` at the TOP level, and is an independent second source. The
# old code took EVENT_JSON *or* CONTEXT_JSON with `:-`, so whenever the event
# arrived the context was never consulted.
#
# Order: first non-empty wins. If none yields a path, this still REFUSES rather
# than guessing -- and the refusal is right, because the plugin command's cwd is
# HERDR_PLUGIN_ROOT and never the worktree, so $PWD could not stand in for it.
if command -v python3 >/dev/null 2>&1; then
  IFS=$'\x1f' read -r WT_PATH WS_ID_J PANE_ID_J BRANCH <<EOF
$(python3 -c '
import json, os


def load(name):
    try:
        doc = json.loads(os.environ.get(name) or "")
    except Exception:
        return {}
    return doc if isinstance(doc, dict) else {}


event = load("HERDR_PLUGIN_EVENT_JSON")
context = load("HERDR_PLUGIN_CONTEXT_JSON")


def dig(doc, *path):
    cur = doc
    for key in path:
        if not isinstance(cur, dict):
            return ""
        cur = cur.get(key, "")
    return cur if isinstance(cur, str) else ""


path = (
    dig(event, "data", "worktree", "path")
    or dig(event, "data", "workspace", "worktree", "checkout_path")
    or dig(context, "worktree", "checkout_path")
    or dig(context, "workspace_cwd")
    # The hand-made shape an operator can still pipe in by hand. Kept
    # deliberately: the documented emergency procedure uses it.
    or dig(event, "worktree", "path")
    or dig(event, "worktree", "cwd")
    or dig(event, "workspace", "cwd")
    or dig(event, "cwd")
)
workspace = (
    dig(event, "data", "workspace", "workspace_id")
    or dig(event, "workspace", "workspace_id")
    or dig(event, "workspace_id")
    or dig(context, "workspace_id")
)
pane = (
    dig(event, "data", "workspace", "root_pane", "pane_id")
    or dig(event, "workspace", "root_pane", "pane_id")
    or dig(event, "pane", "pane_id")
    or dig(event, "pane_id")
)
branch = (
    dig(event, "data", "worktree", "branch")
    or dig(event, "worktree", "branch")
    or dig(event, "branch")
)
# US (0x1f), never a space: a checkout path may contain one, and the previous
# space-joined line would have split such a path across two fields.
print("\x1f".join((path, workspace, pane, branch)))
')
EOF
  # Unconditional. There is no inherited value to lose, and there must not be.
  WS_ID="${WS_ID_J:-}"
  PANE_ID="${PANE_ID_J:-}"
fi

# The event for `worktree_created` cannot carry a pane id: its `WorkspaceInfo`
# carries `active_tab_id` and has no `root_pane` field at all (MEASURED
# 2026-09-03 against `herdr api schema --json`, the protocol's own contract,
# `WorkspaceInfo.required`). So the pane is resolved FROM THE TARGET WORKSPACE,
# which the event does give. `pane list --workspace <id>` is anchored to that
# workspace; the ambient focus is not, and that is the whole difference.
if [ -z "$PANE_ID" ] && [ -n "$WS_ID" ] && ! core_skip "pane list" && command -v python3 >/dev/null 2>&1; then
  PANE_ID="$("$HERDR" pane list --workspace "$WS_ID" 2>/dev/null | python3 -c '
import json, sys
try:
    panes = json.load(sys.stdin)["result"]["panes"]
except (ValueError, KeyError, TypeError):
    raise SystemExit(0)
for pane in panes:
    if isinstance(pane, dict) and isinstance(pane.get("pane_id"), str):
        print(pane["pane_id"])
        break
' 2>/dev/null)"
fi

if [ -z "$WT_PATH" ] && [ -n "$WS_ID" ] && ! core_skip "workspace get" && command -v python3 >/dev/null 2>&1; then
  # `result.workspace.cwd` until 2026-09-03. There is no `cwd` key at any depth
  # of this response -- VERIFIED by a live `herdr workspace get w3Q` and against
  # `WorkspaceInfo` in `herdr api schema --json`, whose only path field is
  # `worktree.checkout_path`. So this raised KeyError on every call, and a bare
  # `except Exception: pass` ate it. A silent recovery path that could never
  # recover, written by us, in the shape we spend this repository hunting.
  #
  # `worktree` is nullable in the schema (a workspace need not be a worktree),
  # so TypeError is caught beside KeyError rather than assumed away.
  WT_PATH="$("$HERDR" workspace get "$WS_ID" 2>/dev/null | python3 -c '
import json, sys
try:
    print(json.load(sys.stdin)["result"]["workspace"]["worktree"]["checkout_path"])
except (ValueError, KeyError, TypeError) as exc:
    print(f"workspace get gave no checkout path: {type(exc).__name__}",
          file=sys.stderr)')"
fi

if [ -z "$WT_PATH" ] || [ ! -d "$WT_PATH" ]; then
  log "STOP: the event did not say which worktree to provision, and this"
  log "      script does not guess. Nothing was changed."
  notify "YARD: bootstrap could not find the worktree" \
    "HERDR_PLUGIN_EVENT_JSON carried no usable path"
  exit 1
fi

# Somebody else's repository: do nothing, quietly, and succeed.
if [ ! -f "$WT_PATH/scripts/utils/paths.py" ] || [ ! -f "$WT_PATH/pyproject.toml" ]; then
  log "not a HEADING OS engine checkout — nothing to do"
  exit 0
fi

cd "$WT_PATH" || { log "STOP: cannot enter $WT_PATH"; exit 1; }

# ─────────────────────────────────────────────────────────────
#  Now, and only now, the status file can have an absolute path.
# ─────────────────────────────────────────────────────────────
STATUS_FILE="$(pwd)/.claude/.yard-bootstrap-status"
mkdir -p "$(dirname "$STATUS_FILE")"

# THE TWO PYTEST RUNS KEEP THEIR OUTPUT, and it lands here, beside the status
# file, inside this yard. Both went to /dev/null until 2026-09-22, so a step
# that refused destroyed the only account of WHY in the same second it was
# produced: four observed refusals of step 9 and not one traceback among them.
# The refusal lines below name the file, because a log nobody is pointed at is
# the same as no log. Per-checkout, like the status file, and worthless
# anywhere else; `.gitignore` carries the matching line.
TREE_CLEAN_LOG="$(pwd)/.claude/.yard-bootstrap-tree-clean.log"
CANARY_LOG="$(pwd)/.claude/.yard-bootstrap-canary.log"
LAST_STEP=0
PROBE=""
# The directories step 10 CREATED for the probe, deepest first, and only those.
# MEASURED 2026-09-27: cleanup removed the probe file alone, so the directory
# `mkdir -p` made for it (the first candidate then, a legacy top-level admin
# directory the data repository has since removed) stayed behind empty in
# every fresh yard. A directory that existed before the probe is never listed
# here, so it is never removed.
PROBE_DIRS=()

write_status() {   # write_status <status> <step>
  printf '{"status":"%s","step":%s,"timestamp":"%s","version":"%s"}\n' \
    "$1" "$2" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$BOOTSTRAP_VERSION" \
    > "${STATUS_FILE}.tmp" && mv "${STATUS_FILE}.tmp" "$STATUS_FILE"
}

cleanup_probe() {
  [ -n "$PROBE" ] && rm -f "$PROBE"
  PROBE=""
  local dir
  # `rmdir` refuses a directory that is not empty, which is the point: if
  # anything else was written there meanwhile, it stays.
  for dir in ${PROBE_DIRS[@]+"${PROBE_DIRS[@]}"}; do
    rmdir "$dir" 2>/dev/null || break
  done
  PROBE_DIRS=()
  return 0
}

# THE LABEL, on every path that ends with a healthy yard. It was applied only at
# the end of a full run, so a yard re-opened with `herdr worktree open` took the
# short-circuit below and kept a bare label (MEASURED 2026-09-27).
apply_label() {
  if [ -z "$BRANCH" ]; then
    BRANCH="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
  fi
  if [ -n "$WS_ID" ] && [ -n "$BRANCH" ] && [ "$BRANCH" != "HEAD" ] \
      && ! core_skip "workspace rename"; then
    # THE WORKSPACE ID GOES IN THE LABEL, NEVER IN THE BRANCH OR THE PATH.
    #
    # The operator asked on 2026-09-06 for the code he hears from the assistant
    # ("w5M") to be findable in the sidebar. It belongs here and nowhere more
    # permanent, because the id is EPHEMERAL and the yard is not: the slug yard
    # was w5N, then w5Q, then w5R within one hour on that day, each time its
    # pane died and the workspace was recreated. A branch named `w5N-...` would
    # have been wrong an hour later and wrong forever after, while the branch,
    # the checkout path and the transcript slug all outlived every id.
    #
    # A label is derived, so it is simply rewritten on the next open. That is
    # the whole reason this is safe.
    #
    # `YARD/` is not prepended any more: a branch already named `yard-...` came
    # out as `YARD/yard-slug-one-owner`, which said the same word twice and
    # crowded out the part that identifies the work. The `yard-` prefix is
    # stripped for display only; the branch itself keeps whatever it was created
    # with, because the path and the slug are derived from it.
    DISPLAY_BRANCH="${BRANCH#YARD/}"
    DISPLAY_BRANCH="${DISPLAY_BRANCH#yard-}"
    LABEL="$WS_ID · $DISPLAY_BRANCH"
    "$HERDR" workspace rename "$WS_ID" "$LABEL" >/dev/null 2>&1 || true
  fi
}

fail() {           # fail <step> <reason>
  cleanup_probe
  write_status "failed" "$1"
  log "STOP at step $1: $2"
  badge "BROKEN" "YARD BROKEN"
  notify "YARD: the engine/data contour is broken" "step $1: $2" request
  exit 1
}

# ONE trap for the signals, and one for EXIT that only tidies. Every deliberate
# refusal goes through `fail` instead of relying on an ERR trap, because an
# explicit `exit` inside `if ! ...` does not fire one.
on_signal() { cleanup_probe; write_status "failed" "$LAST_STEP"; exit 1; }
trap on_signal INT TERM
trap cleanup_probe EXIT

# Idempotency: never touch a healthy YARD.
if [ "$DOCTOR_ONLY" -eq 0 ] && [ -f "$STATUS_FILE" ]; then
  CURRENT="$(python3 -c '
import json, sys
try:
    print(json.load(open(sys.argv[1])).get("status", "unknown"))
except Exception:
    print("unknown")' "$STATUS_FILE" 2>/dev/null || echo unknown)"
  if [ "$CURRENT" = "ok" ] && [ "${FORCE_BOOTSTRAP:-0}" != "1" ]; then
    log "bootstrap already complete; FORCE_BOOTSTRAP=1 to run it again"
    apply_label       # a re-open needs its label; it never starts an agent
    exit 0
  fi
fi

# ─────────────────────────────────────────────────────────────
# 1. HELM, from git. No path arithmetic.
# ─────────────────────────────────────────────────────────────
LAST_STEP=1; write_status "in_progress" 1
HELM_ROOT="$(git rev-parse --git-common-dir 2>/dev/null)" \
  || fail 1 "not a git repository"
case "$HELM_ROOT" in
  /*) : ;;
  *)  HELM_ROOT="$(cd "$HELM_ROOT" 2>/dev/null && pwd)" || fail 1 "cannot resolve the shared git directory" ;;
esac
HELM_ROOT="${HELM_ROOT%/.git}"
[ -d "$HELM_ROOT" ] || fail 1 "HELM does not exist at $HELM_ROOT"
log "HELM: $HELM_ROOT"

# HOS-598 review round 2 (N3): the yard alphabet, read from
# `scripts/utils/yard_code.py` (YARD_BRANCH, a-z 0-9 and -; the copy is chosen
# below, review round 7, I9), the one every
# reader of a merge sentence uses. A yard on a branch outside it could never be
# closed by the relay, so it is refused here, before anything is provisioned.
if [ "$DOCTOR_ONLY" -eq 0 ]; then
  # Review round 5 (N5): the branch HEAD names, read as a ref, so a tag of the same name cannot
  # turn it into heads/<name>. Review round 7 (N17): exit 1 is a detached HEAD, which has no branch
  # and is not checked; any other failure of git stops the bootstrap rather than skipping the check.
  # Contract (M039, HOS-608 nit 20, HOS-615): git 2.56.1's builtin/symbolic-ref.c, read 2026-12-14:
  # `check_symref` with -q returns 1, printing nothing, when HEAD is not a symbolic ref (a detached
  # HEAD); a missing ref is die("No such ref"), which usage.c ends with exit(128); success puts the
  # full ref name, refs/heads/<branch>, and returns 0.
  YARD_HEAD="$(git symbolic-ref -q HEAD 2>/dev/null)"
  HEAD_RC=$?
  case "$HEAD_RC" in
    0|1) : ;;
    *) fail 1 "git could not read the branch of $WT_PATH (git symbolic-ref exit $HEAD_RC), so the yard alphabet cannot be checked" ;;
  esac
  YARD_HEAD="${YARD_HEAD#refs/heads/}"
  if [ -n "$YARD_HEAD" ]; then
    # Review round 7 (I9): the first copy of yard_code.py that defines the alphabet. Review round 11
    # (finding 14): in order HELM's, the yard checkout's own, then the one beside this script, because
    # the relay that must later accept the merge sentence reads HELM's; a yard branch that widened its
    # own copy is checked against HELM's. A copy that
    # predates YARD_BRANCH_RE is passed over, not taken as a failure; none defining it fails below (N6).
    # Review round 8 (N28): only that case is passed over. A copy that does not load (a SyntaxError, an
    # ImportError) stops the check with exit 3, and every copy passed over is printed.
    # HOS-615 (HOS-608 index 17): "outside" is exit 4, which no uncaught exception produces (Python's is 1);
    # a copy whose path cannot be examined (an OSError from os.stat other than FileNotFoundError, such as a
    # directory the bootstrap's user cannot search) is exit 3, "could not be checked", never a fall-through
    # to the next copy; every exit 3 prints the copies passed over. Review round 1 (1:1): os.stat, never
    # Path.is_file, which since Python 3.14 is os.path.isfile and reads every OSError as "no file".
    YARD_CHECK=0
    python3 -I -c '
import importlib.util, os, stat, sys
why = []
def stop(text):
    for w in why:
        print(f"passed over {w}", file=sys.stderr)
    print(text, file=sys.stderr)
    sys.exit(3)
for n, path in enumerate(sys.argv[2:]):
    try:
        present = stat.S_ISREG(os.stat(path).st_mode)
    except FileNotFoundError:
        present = False
    except OSError as exc:
        stop(f"{path} could not be examined: {type(exc).__name__}: {exc}")
    if not present:
        why.append(f"{path}: no file")
        continue
    try:
        spec = importlib.util.spec_from_file_location(f"_hos_yard_code_{n}", path)
        code = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(code)
    except Exception as exc:
        stop(f"{path} did not load: {type(exc).__name__}: {exc}")
    try:
        alphabet = code.YARD_BRANCH_RE
    except AttributeError:
        why.append(f"{path}: predates YARD_BRANCH_RE")
        continue
    for w in why:
        print(f"passed over {w}", file=sys.stderr)
    sys.exit(0 if alphabet.fullmatch(sys.argv[1]) else 4)
print("the yard alphabet did not load: " + "; ".join(why), file=sys.stderr)
sys.exit(3)' "$YARD_HEAD" "$HELM_ROOT/scripts/utils/yard_code.py" "$PWD/scripts/utils/yard_code.py" \
      "${BOOTSTRAP_DIR:-/nonexistent}/../../utils/yard_code.py" || YARD_CHECK=$?
    # Review round 5 (N6): "outside the alphabet" only when the check ran and said so.
    case "$YARD_CHECK" in
      0) : ;;
      4) fail 1 "branch $YARD_HEAD is outside the yard alphabet (a-z 0-9 and -); create the yard again with such a name" ;;
      *) fail 1 "the yard alphabet could not be checked for $YARD_HEAD (exit $YARD_CHECK): a copy of scripts/utils/yard_code.py could not be read or did not load" ;;
    esac
  fi
fi

if [ "$DOCTOR_ONLY" -eq 0 ]; then
  # ───────────────────────────────────────────────────────────
  # 2. The environment: copied, then CORRECTED.
  #
  # `WORKSPACE_ROOT` is stripped, and this is the step nobody had. MEASURED
  # 2026-09-03: `get_workspace_root()` reads that variable FIRST, and every
  # guard downstream derives its inspected tree from that call. One line
  # carried over from HELM points tree-clean, the leak guard and
  # classification-health at the untouched main clone. Nothing errors. Each
  # reports clean. It is the 2026-06-22 failure shape written in a config file.
  # ───────────────────────────────────────────────────────────
  LAST_STEP=2
  # The sibling of HELM by the one rule, `sibling_data_root()` in this
  # checkout's `scripts/utils/paths.py` (HOS-313), loaded by path with the
  # system `python3` because `.venv` does not exist yet: `.heading-os-data`, or
  # the stamped `data` beside a HELM folder named `engine`.
  DATA_ROOT="${HEADING_OS_DATA:-$(python3 -I -c '
import importlib.util, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("_hos_paths", sys.argv[1])
paths = importlib.util.module_from_spec(spec)
spec.loader.exec_module(paths)
print(paths.sibling_data_root(Path(sys.argv[2])) or "")' "$PWD/scripts/utils/paths.py" "$HELM_ROOT")}"
  [ -n "$DATA_ROOT" ] || fail 2 "no data overlay beside $HELM_ROOT"
  [ -d "$DATA_ROOT" ] || fail 2 "no data overlay at $DATA_ROOT"
  if [ -f "$HELM_ROOT/.env" ]; then cp "$HELM_ROOT/.env" .env; else : > .env; fi
  grep -v -E '^[[:space:]]*(WORKSPACE_ROOT|HEADING_OS_DATA)=' .env > .env.tmp \
    && mv .env.tmp .env
  printf '\nHEADING_OS_DATA=%s\n' "$DATA_ROOT" >> .env
  chmod 600 .env 2>/dev/null || true
  log "HEADING_OS_DATA=$DATA_ROOT"
  write_status "in_progress" 2

  # ───────────────────────────────────────────────────────────
  # 3. Close publishing from this copy.
  #
  # The engine repository is PUBLIC, so any branch pushed from a task is
  # visible immediately, not only `main`. `--worktree` binds the setting to
  # this checkout alone and needs `extensions.worktreeConfig`, which is
  # already true on this repository (MEASURED 2026-09-03).
  # ───────────────────────────────────────────────────────────
  LAST_STEP=3
  if [ "$(git -C "$HELM_ROOT" config --get extensions.worktreeConfig 2>/dev/null)" != "true" ]; then
    git -C "$HELM_ROOT" config extensions.worktreeConfig true \
      || fail 3 "cannot enable per-worktree config in HELM"
  fi
  git config --worktree remote.origin.pushurl "DISABLED://use-helm-to-publish" \
    || fail 3 "cannot disable the push url for this worktree"
  write_status "in_progress" 3

  # ───────────────────────────────────────────────────────────
  # 4. Dependencies. Nothing above here used .venv, because there was none.
  #
  # The flags are NOT optional, and they are the ones CLAUDE.md § Setup step 2
  # already prescribes for a fresh clone: `uv sync --all-extras --group dev`.
  # A YARD is a fresh clone in every sense that matters here, so it needs the
  # same environment; anything less builds a checkout that cannot run the suite
  # it exists to run.
  #
  # This read `uv sync --quiet` until 2026-09-03, which installs the core
  # dependencies only. MEASURED 2026-09-03 in the YARD at .yard/.heading-os/
  # test-123 against HELM: `import telethon` and `import cryptography` both
  # succeeded in HELM's .venv and both raised ModuleNotFoundError in the YARD's,
  # and the full suite reported 229 failures there against a HELM-shaped
  # environment. The failures were pure environment noise -- absent optional
  # extras, plus pytest-xdist and pre-commit from the dev group.
  #
  # Why that is worse than a slow first run. A YARD exists so engine work can be
  # judged in isolation, and a task cannot tell its own regression from 229
  # pre-existing failures it did not cause. The bare sync did not slow the YARD
  # down; it removed the YARD's reason to exist. The first run costs more
  # wall-clock, once, per worktree.
  #
  # `--all-extras` covers every name in [project.optional-dependencies]. The
  # `all` extra there is an aggregate of the other nine, so `--all-extras` and
  # `--extra all` resolve to the same set; the flag is used because it needs no
  # maintenance when a tenth extra lands.
  # ───────────────────────────────────────────────────────────
  LAST_STEP=4; badge "setup" "YARD provisioning"
  command -v uv >/dev/null 2>&1 || fail 4 "uv is not on PATH"
  uv sync --all-extras --group dev --quiet \
    || fail 4 "uv sync --all-extras --group dev failed"
  write_status "in_progress" 4

  # ───────────────────────────────────────────────────────────
  # 5. Arm the PreToolUse walls IN THIS COPY.
  #
  # `.claude/settings.local.json` is gitignored, so a fresh worktree does not
  # have it (MEASURED 2026-09-03) and ELEVEN walls are unregistered, including
  # the release gate and the secret scanner. `setup-platform.sh` derives the
  # workspace from its own `${BASH_SOURCE[0]}`, so running THIS copy writes
  # into THIS copy and leaves HELM alone.
  # ───────────────────────────────────────────────────────────
  LAST_STEP=5
  ./scripts/setup-platform.sh >/dev/null 2>&1 || fail 5 "setup-platform.sh failed"

  # The overlay write guard, armed and PROVEN. It belongs to this step because
  # this is the arming step, and it comes after step 4 because `uv sync`
  # rebuilds site-packages and deletes the `.pth` that arms the guard outside
  # pytest. Nothing put it back, so MEASURED 2026-09-03 every YARD on this
  # machine ran with the guard off in every process except pytest.
  #
  # A report is not proof, and this is the case that shows why. The guard also
  # reported itself armed while wrapping NOTHING, because
  # `_structural_overlay_root()` looked for `.heading-os-data` beside the
  # checkout and a worktree does not sit beside it. Armed-over-nothing and
  # armed-and-working printed the same word. So the check below is a real
  # write into the real overlay that MUST be refused, in the same spirit as the
  # canary at step 10.
  ".venv/bin/python" scripts/overlay-guard-install.py --install >/dev/null 2>&1 \
    || fail 5 "the overlay write guard could not be installed into this venv"
  HEADING_OS_OVERLAY_GUARD=refuse ".venv/bin/python" - <<'PROBE' \
    || fail 5 "the overlay write guard did not refuse a write into the operator's overlay"
import os
import sys

sys.path.insert(0, os.getcwd())
from scripts.utils.overlay_write_guard import _structural_overlay_root

root = _structural_overlay_root()
if root is None:
    # A public clone with no overlay beside it. Nothing to guard, and saying so
    # is honest; claiming a passed proof would not be.
    print("no overlay beside this clone", file=sys.stderr)
    sys.exit(0)

probe = os.path.join(str(root), ".yard-overlay-guard-canary")
try:
    with open(probe, "w") as handle:
        handle.write("canary")
except Exception:
    sys.exit(0)          # refused: the guard is real

# It did NOT refuse. Remove what should never have been written, then fail.
try:
    os.unlink(probe)
except OSError:
    pass
sys.exit(1)
PROBE
  write_status "in_progress" 5

  LAST_STEP=6
  .venv/bin/python -c '
import json, sys
cfg = json.load(open(".claude/settings.local.json"))
pre = cfg.get("hooks", {}).get("PreToolUse", [])
if not any("_dispatch.py" in json.dumps(entry) for entry in pre):
    sys.exit(1)' \
    || fail 6 "the PreToolUse walls are not registered in this copy"

  # CodeGraph: this copy's own code map, opened inside each session's own
  # CodeGraph process. Operator decision 2026-10-09 ("yes" to variant A).
  #
  # Without it a YARD has no `.codegraph/` (it is gitignored), so the
  # graph-first wall in `.claude/hooks/_dispatch.py` stands down here, and
  # pointing CodeGraph at HELM's index answers about `main`, not this branch.
  # MEASURED 2026-10-09 in a yard holding an edited `approve_backfill`: HELM's
  # index returned the pre-edit body labelled "current on-disk source"; the
  # yard's own index returned the edit. `init` took 4.8 s for 574 files, peaked
  # at 831 MB, wrote 48 MB, installed no git hook and left no process running.
  #
  # CODEGRAPH_NO_DAEMON=1 goes into THIS copy's settings env, which reaches the
  # session's CodeGraph process (MEASURED 2026-10-09: the CLAUDE_HANDOFF_* keys
  # of a yard's settings.local.json were in that process's /proc environ).
  # Without it a session starting where `.codegraph/` exists spawns a detached
  # daemon that outlives the session by 5 minutes, which a YARD must not do.
  # HELM's own settings are untouched. CodeGraph is an aid, not a wall, so a
  # failure here is logged and the YARD is still provisioned.
  if command -v codegraph >/dev/null 2>&1; then
    # Its output goes to this script's own log only on failure: a file here
    # would be a new ignored address inside the engine checkout.
    CG_OUT="$(CODEGRAPH_NO_DAEMON=1 codegraph init -y . 2>&1)" \
      || log "codegraph init failed, the YARD works without a code map: $(printf '%s' "$CG_OUT" | tail -n 5)"
  else
    log "codegraph is not on PATH; this YARD has no code map"
  fi
  .venv/bin/python -c '
import json, os
path = ".claude/settings.local.json"
cfg = json.load(open(path))
cfg.setdefault("env", {})["CODEGRAPH_NO_DAEMON"] = "1"
with open(path + ".tmp", "w") as f:
    json.dump(cfg, f, indent=2)
    f.write("\n")
os.replace(path + ".tmp", path)' \
    || log "could not set CODEGRAPH_NO_DAEMON in .claude/settings.local.json; a session here may start a CodeGraph daemon"
  write_status "in_progress" 6
fi

# ─────────────────────────────────────────────────────────────
# 7. The data root resolves OUTSIDE the engine.
#
# Sibling auto-discovery cannot work from here: a YARD lives under
# `.yard/<name>/`, so `../.heading-os-data` is `.yard/.heading-os-data`, which
# does not exist, and the seam falls through to demo mode. MEASURED
# 2026-09-03: `get_data_root()` answered `<worktree>/examples`.
# ─────────────────────────────────────────────────────────────
LAST_STEP=7
.venv/bin/python -c 'from scripts.utils.paths import assert_data_root_external; assert_data_root_external()' \
  || fail 7 "the data root did not resolve outside this checkout"
write_status "in_progress" 7

# 8. And the WORKSPACE root is THIS copy. Checks the result, not the intent.
LAST_STEP=8
.venv/bin/python -c '
import pathlib, sys
from scripts.utils.paths import get_workspace_root
here = pathlib.Path.cwd().resolve()
resolved = get_workspace_root().resolve()
if resolved != here:
    print(f"get_workspace_root()={resolved} but this checkout is {here}",
          file=sys.stderr)
    sys.exit(1)' \
  || fail 8 "the workspace root points somewhere other than this checkout (WORKSPACE_ROOT set?)"
write_status "in_progress" 8

# 9. The tree-clean wall passes on a clean tree.
LAST_STEP=9
.venv/bin/python -m pytest tests/test_engine_tree_clean.py -q > "$TREE_CLEAN_LOG" 2>&1 \
  || fail 9 "tests/test_engine_tree_clean.py fails on a clean tree here; the run's own output is at $TREE_CLEAN_LOG"
write_status "in_progress" 9

# ─────────────────────────────────────────────────────────────
# 10. THE CANARY. The point of this whole script.
#
# Confirming a guard is switched on is not enough: a guard pointed at the wrong
# tree also reports clean, and the two are indistinguishable by their result.
# So a decoy goes into a path the engine itself classifies as not engine, and
# the wall is REQUIRED to fail on it.
#
# The probe path is chosen, not assumed. `repo_carried_paths()` asks git with
# `ls-files --others --exclude-standard`, so a file git IGNORES is invisible to
# the wall. MEASURED 2026-09-03 against the eight private directories the
# original specification told this script to try: SIX are gitignored, and only
# `docs/security/` and `auto-memory/` route non-engine AND are visible.  (leak-guard: ok, routing examples)
#
# The candidates now come from `config/routing-map.yaml` itself rather than from
# a list written here, which changes that measurement: over the map's 80 rules,
# 7 candidates survive the same filter, not 2. Two reasons for the swap, and the
# second is why the list was replaced rather than trimmed to the two that
# worked. A private directory added to the map next month becomes a candidate
# without anyone remembering this file. And a literal like the CRM contacts
# directory sitting in engine code is exactly the shape `scripts/leak-guard.py`
# exists to refuse; it refused two of the eight on 2026-09-03, and it was right
# to, because a reader cannot tell a path being TESTED from a path being USED.
#
# `.claude/` is excluded. Its subtrees are this agent's own runtime -- session
# transcripts, hook state -- and the first survivor in sort order is
# `.claude/projects/`. A decoy is a file something else may be writing to at the  (leak-guard: ok, Claude Code's own directory)
# same moment, and the canary needs a directory that is inert.
#
# If no candidate survives the filter, this REFUSES. The earlier version logged
# "guards not confirmed" and carried on, which is a script behaving in the most
# dangerous case exactly as it behaves in the safe one.
# ─────────────────────────────────────────────────────────────
LAST_STEP=10
PROBE="$(.venv/bin/python -c '
import subprocess, sys
try:
    from scripts.utils.workspace import load_routing_map, routing_verdict
except Exception:
    sys.exit(0)
try:
    keys = sorted(load_routing_map()["rules"])
except Exception:
    sys.exit(0)
for key in keys:
    if key.startswith(".claude/"):
        continue
    # A rule may name a FILE. Appending the probe name to one would ask git
    # about a path under a regular file and then mkdir a directory named after
    # it, so keep only DIRECTORY keys, which end in "/". The extension test this
    # replaced let `LICENSE` through and refused `.devcontainer/` (HOS-232).
    if not key.endswith("/"):
        continue
    rel = key.rstrip("/") + "/.yard-canary-probe.md"
    # Not engine is what a decoy needs: since HOS-232 the map holds no data
    # rules, so a candidate here is REFUSED (outside the engine allowlist)
    # rather than private, and the tree-clean wall flags both alike.
    try:
        if routing_verdict(rel) == "engine":
            continue
    except Exception:
        continue
    if subprocess.run(["git", "check-ignore", "-q", rel]).returncode != 0:
        print(rel)
        break
' 2>/dev/null)"

[ -n "$PROBE" ] || fail 10 "no probe path survives the gitignore filter, so the guards cannot be proved here"

PROBE_PARENT="$(dirname "$PROBE")"
while [ "$PROBE_PARENT" != "." ] && [ ! -e "$PROBE_PARENT" ]; do
  PROBE_DIRS+=("$PROBE_PARENT")
  PROBE_PARENT="$(dirname "$PROBE_PARENT")"
done
mkdir -p "$(dirname "$PROBE")"
printf 'Temporary decoy for the YARD guard probe. Removed automatically.\n' > "$PROBE"
log "canary: $PROBE"

# ONE test, not the file. Step 9 already ran all of it on the clean tree, and
# MEASURED 2026-10-12 with this decoy in place, the whole file reported 1
# failed and 22 passed: the failure was this test, the only one that scans the
# checkout. The other 22 drive the detector over their own fixtures and prove
# nothing about this copy a second time.
#
# Exit 1 is REQUIRED, not merely non-zero. A renamed test makes pytest exit 4
# ("not found"), and a canary that read any non-zero as "the wall saw the
# decoy" would then pass over a probe nothing looked at.
CANARY_TEST="tests/test_engine_tree_clean.py::test_engine_tree_has_no_data_artifacts"
.venv/bin/python -m pytest "$CANARY_TEST" -q > "$CANARY_LOG" 2>&1
CANARY_RC=$?
if [ "$CANARY_RC" -eq 0 ]; then
  fail 10 "the tree-clean wall did not see the decoy at $PROBE — it is inspecting a different tree; what that run reported is at $CANARY_LOG"
fi
if [ "$CANARY_RC" -ne 1 ]; then
  fail 10 "the canary run of $CANARY_TEST did not run the test (pytest exit $CANARY_RC), so the decoy at $PROBE proved nothing; its output is at $CANARY_LOG"
fi
cleanup_probe
log "canary passed: the guards fire in this copy"
write_status "in_progress" 10

# ─────────────────────────────────────────────────────────────
# 11. Ready.
# ─────────────────────────────────────────────────────────────
LAST_STEP=11
write_status "ok" 11

# IS THIS AN AGENT OUR WALLS CAN HOLD? (HOS-434) Asked once, here, before the
# occupancy scan and both launch branches, so no road starts it. Every exit
# but 0 refuses, a missing .venv or module included: fail closed. The contour
# is intact, so the status file keeps `ok` at step 11; the exit is 3, "contour
# ok, agent not started", and no "start it as" hint is printed, because the
# command it would print is the one refused.
AGENT_REFUSAL_FILE="$WT_PATH/.claude/.yard-agent-refusal"
if ! AGENT_VERDICT="$("$WT_PATH/.venv/bin/python" "$WT_PATH/scripts/utils/yard_agent_command.py" "$AGENT_CMD" 2>&1)"; then
  log "agent command REFUSED: $AGENT_CMD"
  log "reason: ${AGENT_VERDICT:-the check could not run}"
  printf '%s\nreason: %s\n' "$AGENT_CMD" "${AGENT_VERDICT:-the check could not run}" > "$AGENT_REFUSAL_FILE"
  badge "refused" "YARD ready, agent REFUSED"
  log "STOP: the yard is provisioned but its agent was refused (see $AGENT_REFUSAL_FILE)"
  exit 3
fi

badge "ok" "YARD ready"
log "contour intact"

# scan_occupant <pane json> <pane id>: one line per agent already standing in
# this checkout. The pane half is asked only with a pane id (the TUI); the
# /proc half always. Shared by both launch branches below.
scan_occupant() {
  PANE_JSON="$1" python3 - "$WT_PATH" "$2" <<'PROBE' 2>/dev/null
import json, os, sys
root = os.path.realpath(sys.argv[1])
pane_id = sys.argv[2]
# No pane id is herdr-core: there is no pane to ask, so only /proc is.
if pane_id:
    try:
        pane = json.loads(os.environ.get("PANE_JSON") or "")["result"]["pane"]
        agent = pane.get("agent")
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"pane {pane_id} could not be read ({type(exc).__name__}), so whether "
              f"an agent already stands in it cannot be established")
    else:
        if isinstance(agent, str) and agent:
            print(f"pane {pane_id} already runs an agent ({agent})")
for entry in os.scandir("/proc"):
    if not entry.name.isdigit():
        continue
    try:
        cwd = os.readlink(f"/proc/{entry.name}/cwd")
        argv = open(f"/proc/{entry.name}/cmdline", "rb").read().split(b"\0")
    except OSError:
        continue
    if cwd != root and not cwd.startswith(root + os.sep):
        continue
    if os.path.basename(argv[0]) != b"claude":
        continue
    try:
        env = open(f"/proc/{entry.name}/environ", "rb").read().split(b"\0")
    except OSError:
        env = []
    marked = any(v.startswith(b"HEADING_OS_YARD=") and v.split(b"=", 1)[1]
                 for v in env)
    print(f"agent pid {entry.name} already runs in this checkout "
          f"{'with' if marked else 'WITHOUT'} HEADING_OS_YARD")
PROBE
}

if [ "$DOCTOR_ONLY" -eq 0 ]; then
  apply_label

  if [ "$AUTOSTART" = "1" ] && [ -n "$PANE_ID" ]; then
    # HEADING_OS_YARD is exported into the AGENT PROCESS, not written to .env.
    # The Bash tool does not load .env, so a marker written there is never set
    # for the commands the agent runs -- a draft called that a mechanical rule
    # and it was never once true. Process inheritance reaches the agent, its
    # shells, their children, and the git hooks those children run.
    #
    # NO `exec`, and that word is the whole reason this comment exists.
    # `exec` REPLACES the pane's shell with the agent, so the pane holds one
    # process and no fallback: the moment Claude Code exits for any reason,
    # nothing is left, herdr hangs the pane up, and the workspace VANISHES from
    # the sidebar. The yard then looks deleted while its checkout and branch are
    # untouched on disk.
    #
    # MEASURED 2026-09-06, three times in one day, each within 5-14 s of the
    # operator focusing the workspace to look at it:
    #     w5H  04:52:48 focus -> 04:52:55 pane exit code 0
    #     w5N  05:53:30 focus -> 05:53:44 pane exit code 0
    #     w5Q  06:05:01 focus -> 06:05:06 pane exit code 0
    # The third he reported directly: he opened the agents view and pressed Esc.
    # Claude Code exited normally, which is a thing a person is entitled to do,
    # and `exec` turned an ordinary exit into the loss of the workspace.
    #
    # Dropping `exec` costs nothing the marker needs: a `VAR=value command`
    # prefix exports into that command either way. What it buys is a surviving
    # shell, so an exit lands the operator on a prompt in the right directory
    # with the restart printed in front of him.
    # EXPORTED into the shell, not prefixed onto the command. A `VAR=value cmd`
    # prefix reaches that one process and nothing else, so the shell left behind
    # by the exit above carried no marker, and the operator's own
    # `claude --continue` from that prompt would start an agent the yard guards
    # cannot see. That is the same defect measured on w5M this morning, arriving
    # by a different road; the export closes both.
    #
    # `--continue` is in the printed hint because the exit the operator actually
    # performs is Esc in the agents view, and what he wants back is the
    # CONVERSATION, not a fresh one. It resumes the most recent session IN THE
    # CURRENT DIRECTORY, which is this checkout, so it cannot pick up a
    # neighbouring yard's session. The fresh-start form is printed beside it
    # rather than left to be guessed.

    # IS THE PANE ALREADY OCCUPIED? ASKED BEFORE THE LINE IS SENT, NEVER AFTER.
    #
    # `pane run` types into whatever holds the pane. When that is a live agent,
    # the launch line becomes a PROMPT. MEASURED 2026-09-06: an agent started by
    # hand won the race against this line by 0.8 s. MEASURED 2026-09-27: HELM
    # ran `herdr agent start` into a fresh yard's pane while this script was at
    # step 9, the agent came up without HEADING_OS_YARD, and this line arrived
    # in it as a prompt. Until 2026-09-27 the scan below ran AFTER the send, so
    # it could only report the damage it had just done.
    #
    # Two questions, either of which is enough to hold the line back: does
    # herdr report an agent in the pane, and does a `claude` process already
    # run with its cwd in this checkout. The process is matched on argv[0]
    # alone: the earlier scan matched `claude` anywhere in the command line,
    # and the checkout path on this machine contains that word, so the scan's
    # own interpreter reported itself (MEASURED 2026-09-27).
    #
    # A pane that cannot be read holds the line back too. Sending into an
    # unknown pane is the failure; a yard with no agent is one the operator
    # starts by hand from the printed line.
    #
    # ONE SCAN, NO POLLING. An agent this script is about to start does not
    # exist yet; whether it came up with the marker is answered inside its own
    # process by `check_yard_marker` in `.claude/hooks/session-start.py`.
    PANE_JSON="$("$HERDR" pane get "$PANE_ID" 2>/dev/null || true)"
    OCCUPANT="$(scan_occupant "$PANE_JSON" "$PANE_ID")"

    if [ -n "$OCCUPANT" ]; then
      printf '%s\n' "$OCCUPANT" | while IFS= read -r line; do log "$line"; done
      log "the launch line was NOT sent: it would have reached a live agent as a prompt."
      log "if no agent carrying the marker runs here, stop it and start one as:"
      log "  herdr pane run $PANE_ID \"HEADING_OS_YARD=1 $AGENT_CMD\""
      badge "occupied" "YARD ready, agent NOT started"
      notify "YARD: agent not started" \
        "pane $PANE_ID is already occupied; start it as: HEADING_OS_YARD=1 $AGENT_CMD" request
    else
      "$HERDR" pane run "$PANE_ID" \
        "export HEADING_OS_YARD=1; $AGENT_CMD; echo; echo 'agent exited. This YARD is intact.'; echo 'Back to the same conversation:  $AGENT_CMD --continue'; echo 'Fresh session instead:         $AGENT_CMD'" \
        >/dev/null 2>&1 \
        || { log "could not start the agent; start it by hand: HEADING_OS_YARD=1 $AGENT_CMD"
             LAUNCH_FAILED=1; }
    fi
  elif [ "$AUTOSTART" = "1" ] && [ "${HEADING_OS_YARD_BACKEND:-}" = core ]; then
    # HERDR-CORE. No pane, so the agent gets its own `hc` terminal named after
    # the branch, started in this checkout with the marker exported, exactly
    # as the TUI line above. Two differences, both measured in HELM 2026-11-18
    # (plan 5a): a bare `claude` under hc opens Claude Code's agents launcher
    # rather than a session, so a first prompt is passed, written WITHOUT an
    # apostrophe so it nests inside the single quotes; and `hc run --keep`
    # replaces a lost program with a shell, so the trailing `exec bash -i`
    # replaces only the wrapper shell after the agent exited, never the agent.
    # The occupancy question keeps only its /proc half: there is no pane.
    # Two fresh window labels, generated once per run: herdr.space and
    # herdr.tab on the agent's terminal make the Windows app show this yard
    # as its own space nested under the engine clone, named after the folder
    # (MEASURED in HELM 2026-11-19 with `hc label`, HOS-379). The ids only
    # have to be new; the window derives the name itself.
    SP="sp$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
    TB="tb$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
    # NODE ON THE AGENT'S PATH, WITHOUT A PROFILE. `bash -c` reads no
    # `.bashrc`, so a node installed by a version manager that `.bashrc` loads
    # (nvm) is missing in the yard, and every node-based hook and MCP server
    # fails there while HELM, started from an interactive shell, keeps them
    # (MEASURED 2026-11-19: HELM's PATH held the nvm node directory, the three
    # herdr-core yards' did not; the Hindsight Stop hook failed "node: not
    # found" in each). The TUI line above runs inside the pane's interactive
    # shell and never had the gap. Reading the profile instead (`bash -lc`,
    # `bash -ic`) is refused by the operator's decision of 2026-11-18, kept in
    # `_HC_SHELL_FORMS` of `.claude/hooks/_dispatch.py`. So the caller's PATH
    # (HELM's, where node resolves) goes into the opening export as a LITERAL,
    # a plain assignment that guard already allows: the agent gets the PATH
    # HELM runs with, no more. Only when every entry is absolute and the value
    # holds no character the guard or the shell would read as more than text;
    # the guard (`_hc_path_keeps_agent`) refuses a printed line otherwise.
    PATH_EXPORT=""
    if command -v node >/dev/null 2>&1; then
      if [[ "$PATH" =~ ^/[A-Za-z0-9_./+@-]*(:/[A-Za-z0-9_./+@-]*)*$ ]]; then
        PATH_EXPORT=" PATH=$PATH"
      else
        log "node is not passed to the agent: this PATH has a relative entry or characters other than plain path text."
      fi
    else
      log "node is not on this PATH: the yard agent starts without it, and node-based hooks will fail there."
    fi
    core_skip "pane get"
    OCCUPANT="$(scan_occupant "" "")"
    if [ -n "$OCCUPANT" ]; then
      printf '%s\n' "$OCCUPANT" | while IFS= read -r line; do log "$line"; done
      log "the agent was NOT started: one already stands in this checkout."
      log "if no agent carrying the marker runs here, stop it and start one as:"
      log "  hc run --bg --no-parent --keep --name $BRANCH --cwd $WT_PATH --label herdr.space=$SP --label herdr.tab=$TB -- bash -c \"export HEADING_OS_YARD=1$PATH_EXPORT; $AGENT_CMD\""
    else
      hc run --bg --no-parent --keep --name "$BRANCH" --cwd "$WT_PATH" --label herdr.space=$SP --label herdr.tab=$TB -- bash -c "export HEADING_OS_YARD=1$PATH_EXPORT; $AGENT_CMD 'Reply with the single word READY, then wait for the brief from HELM.'; echo; echo 'agent exited. This YARD is intact.'; echo 'Back to the same conversation:  $AGENT_CMD --continue'; exec bash -i" \
        >/dev/null 2>&1 \
        || { log "could not start the agent; start it by hand: hc run --bg --no-parent --keep --name $BRANCH --cwd $WT_PATH --label herdr.space=$SP --label herdr.tab=$TB -- bash -c \"export HEADING_OS_YARD=1$PATH_EXPORT; $AGENT_CMD\""
             LAUNCH_FAILED=1; }
    fi
  fi
fi

# A LAUNCH THAT FAILED IS NOT A SUCCESS. The contour is intact, so the status
# file keeps `ok` at step 11, but the exit says the yard has no agent, so a
# caller (`scripts/yard.py create`) does not report a working yard. Until
# 2026-11-18 a failed launch only logged and this exited 0 (HELM review of
# 950a2d7d). Exit 3 is "contour ok, agent not started"; 1 stays "contour
# broken". An occupied pane or checkout starts nothing by design and is not
# a failure here.
if [ "${LAUNCH_FAILED:-0}" = "1" ]; then
  log "STOP: the yard is provisioned but its agent did not start (see the line above)"
  exit 3
fi
exit 0
