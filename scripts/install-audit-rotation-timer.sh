#!/usr/bin/env bash
# Install the weekly audit rotation as a systemd-user timer on Linux/WSL2 (HOS-595).
#
# Usage:
#   scripts/install-audit-rotation-timer.sh
#   HEADING_OS_TZ=America/New_York scripts/install-audit-rotation-timer.sh   # pin a TZ
#   scripts/install-audit-rotation-timer.sh --uninstall                # remove the timer
#
# Renders scripts/templates/systemd/audit-rotation.{service,timer} (substituting
# {{WORKSPACE}}, {{PYTHON}}, {{TZ}}) into ~/.config/systemd/user/, then enables the
# weekly timer. It fires Monday 06:00 in the configured timezone (HEADING_OS_TZ,
# default UTC) and runs scripts/audit-rotation.py --file-issue 10, which files the
# week's slice as ONE Lific issue at backlog marked Source: MAINTENANCE, unless such
# an issue is still open. It audits nothing and dispatches nothing; the operator
# triages the issue. Opt-in: installed only on the operator's word, in HELM.
#
# Needs lific 3.0.0 or newer (LIFIC_MIN_VERSION in scripts/audit-rotation.py).
# The engine's own lific installer pins VERSION of scripts/utils/install_lific.py
# (3.0.4 since HOS-601) and does not upgrade an existing older Lific by itself,
# so an older machine is upgraded by hand before installing this timer; the dry
# run below refuses an older one (HOS-595 review, round 28).
#
# A copy of install-router-accuracy-timer.sh adjusted for these units, keeping its
# template+sed render convention. The timezone is read from the environment (no hardcoded locale),
# so the templates carry no geographic signal and ship in the public engine.
#
# For unattended boot:  loginctl enable-linger "$USER"  (done automatically below)

set -euo pipefail

# HELM only. The systemd unit templates substitute the workspace path into
# WorkingDirectory= and ExecStart=, so running this from a YARD worktree
# points a LIVE daemon at a checkout that is deleted two days later.
source "$(dirname "$0")/lib/require-main-clone.sh"
require_main_clone

# Workspace root = directory containing this script's parent (i.e. scripts/../).
WORKSPACE="$(cd "$(dirname "$0")/.." && pwd)"

DEST_DIR="$HOME/.config/systemd/user"

if ! command -v systemctl >/dev/null 2>&1; then
    echo "systemctl not found - systemd user units require systemd >= 226." >&2
    echo "On WSL2 enable systemd via /etc/wsl.conf:" >&2
    echo "  [boot]" >&2
    echo "  systemd=true" >&2
    exit 5
fi

source "$(dirname "$0")/lib/resolve-python.sh"
source "$(dirname "$0")/lib/render-units.sh"

# Uninstall path: uninstall_units of scripts/lib/render-units.sh, the one
# checked uninstall every timer installer runs: the user manager must answer
# (exit 9), a failed disable removes nothing and exits 1, a failed stop or
# reload exits 1, and the audit-rotation.timer.rejected a refused render keeps
# goes too. The drop-in audit-rotation.timer.d/50-heading-calendar.conf stays,
# on purpose: the operator wrote it (HOS-595 review, rounds 24 and 25).
if [[ "${1:-}" == "--uninstall" || "${1:-}" == "uninstall" ]]; then
    uninstall_units "$DEST_DIR" audit-rotation.timer -- audit-rotation.service
    echo "  [ok] audit-rotation.timer uninstalled."
    exit 0
fi

# Interpreter for the unit's ExecStart=, resolved by the one owner:
# explicit PYTHON wins, else the pinned .venv, else nothing. MEASURED 2026-09-06:
# seven installed units ran on /usr/bin/python3, whose numpy and pyyaml are
# luck rather than a contract, and everything they respawn through
# sys.executable inherited it.
PYTHON="$(resolve_python "$WORKSPACE")"
if [[ -z "$PYTHON" ]]; then
    echo "no $WORKSPACE/.venv/bin/python: run uv sync in $WORKSPACE" >&2
    exit 4
fi

# Unit timezone: HEADING_OS_TZ, else the workspace resolver, else UTC.
TZ_VALUE="$(resolve_unit_tz "$WORKSPACE" "$PYTHON")"

TEMPLATE_DIR="$WORKSPACE/scripts/templates/systemd"

for unit in audit-rotation.service audit-rotation.timer; do
    if [[ ! -f "$TEMPLATE_DIR/$unit" ]]; then
        echo "Template not found: $TEMPLATE_DIR/$unit" >&2
        exit 3
    fi
done

# The unit needs `lific` on its own PATH (the Environment="PATH=..." line of
# audit-rotation.service, %h being $HOME); without it every weekly run would
# fail, so refuse before any unit is written.
UNIT_PATH="$HOME/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
if ! PATH="$UNIT_PATH" command -v lific >/dev/null 2>&1; then
    echo "lific not found on the unit's PATH ($UNIT_PATH): lific 3.0.0 or newer is needed first." >&2
    echo "Run scripts/heading-install.py: it installs the pinned Lific, or refuses an unsafe state (an older" >&2
    echo "Lific, or a database from an earlier one) and says what to do; the weekly run files its issue with it." >&2
    exit 7
fi

# The check below runs under the unit's environment and nothing from this
# shell: env -i, then the user manager's HEADING_OS_* and WORKSPACE_ROOT lines,
# which the unit inherits and which place its data and its tracker
# (manager_env_or_refuse), then the unit's own Environment= lines, the fixed
# PATH and TZ, over them as systemd applies them. Only those manager variables
# are forwarded; any other variable the manager holds is not. So a variable set
# only in this shell cannot make a check pass where the unit would fail, and a
# HEADING_OS_* or WORKSPACE_ROOT set in the manager cannot make the unit fail
# where a check passed (HOS-595 review, round 17).
manager_env_or_refuse
UNIT_ENV=(HOME="$HOME" USER="$USER" ${MANAGER_ENV[@]+"${MANAGER_ENV[@]}"}
          PATH="$UNIT_PATH" TZ="$TZ_VALUE" PYTHONUNBUFFERED=1)

# The weekly run needs a tracker database it may name (tracker_db() in
# scripts/audit-rotation.py: HEADING_OS_LIFIC_DB, or this data repository's own
# lific.db while lific's config names it). Ask the script itself, in a dry run
# (read-only: it creates nothing). Before its freeze and nothing-to-audit exits
# the dry run checks that the database file exists and lific's config names it,
# resolves the audit-rotation store (its lock and the identifiers it filed, the
# registry service `audit-rotation`), asks lific's version (3.0.0 or newer,
# require_lific_version: the one refusal for an older lific, here and at run
# time), and runs lific's own reads of the weekly duplicate check (the
# identifiers it filed, or the marker search when they are lost), so an old
# lific, or one that cannot serve the database, refuses here even on a
# frozen or empty week. Under UNIT_ENV. It runs after load_env, as the weekly
# run does, and prints its reason: the separate data-path.py store check this
# replaced loaded no .env, so a HEADING_OS_DATA set only there failed it with
# advice to add a row that existed, its own reason discarded (HOS-595 review,
# round 24).
if ! preflight="$(cd "$WORKSPACE" && env -i "${UNIT_ENV[@]}" \
        "$PYTHON" scripts/audit-rotation.py --file-issue 1 --dry-run --json 2>&1)"; then
    echo "the weekly run would fail: a dry run under the unit's environment refused:" >&2
    printf '%s\n' "$preflight" | sed 's/^/  /' >&2
    echo "Fix the cause it names, then re-run this installer." >&2
    exit 9
fi

mkdir -p "$DEST_DIR"

for unit in audit-rotation.service audit-rotation.timer; do
    render_unit "$TEMPLATE_DIR/$unit" "$DEST_DIR/$unit" \
        "$WORKSPACE" "$PYTHON" "$TZ_VALUE"
done

# Check the rendered calendar before enabling; on a rejection the helper
# prints the drop-in and the remaining steps, and exits 6.
calendar_or_advise "$DEST_DIR/audit-rotation.timer" "$TZ_VALUE" audit-rotation.timer

systemctl --user daemon-reload
systemctl --user enable --now audit-rotation.timer

# Load-bearing: without linger a user timer stays silent after an unattended
# reboot. Nothing else holds the WSL session up since HOS-7 (2026-09-21).
if ! loginctl show-user "$USER" 2>/dev/null | grep -q '^Linger=yes'; then
    loginctl enable-linger "$USER" 2>/dev/null \
        || echo "  [hint] run once for unattended boot: loginctl enable-linger $USER"
fi

echo "  [ok] systemd user timer installed and enabled: audit-rotation.timer"
echo ""
echo "  Next fire:"
systemctl --user list-timers audit-rotation.timer --no-pager || true
echo ""
echo "  Status:  systemctl --user status audit-rotation.timer"
echo "  Logs:    journalctl --user -u audit-rotation.service -f"
echo "  Test:    .venv/bin/python scripts/audit-rotation.py --file-issue 10 --dry-run"
echo "  Remove:  scripts/install-audit-rotation-timer.sh --uninstall"
