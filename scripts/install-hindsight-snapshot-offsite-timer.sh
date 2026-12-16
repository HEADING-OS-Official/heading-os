#!/usr/bin/env bash
# Install the daily encrypted off-machine copy of the Hindsight snapshot
# (scripts/hindsight-snapshot-offsite.py run) as a systemd-user timer on Linux/WSL2.
#
# Usage:
#   scripts/install-hindsight-snapshot-offsite-timer.sh
#   scripts/install-hindsight-snapshot-offsite-timer.sh --uninstall
#
# Renders scripts/templates/systemd/hindsight-snapshot-offsite.{service,timer} (substituting
# {{WORKSPACE}}, {{PYTHON}}, {{TZ}}) into ~/.config/systemd/user/, then enables a
# daily timer that sends the snapshot, encrypted and verified, to Google Drive.
#
# Before installing: the drive.file token exists (`hindsight-snapshot-offsite.py authorize`,
# once, by hand) and HINDSIGHT_OFFSITE_PASSPHRASE_FILE in .env names a 0600 file.
# Without them every fire fails and says so.
#
# Operator decision: 2026-10-07, HOS-210: Google Drive may hold it, a script makes the
# daily copy, to his personal Gmail. Installing it is HELM's, after the merge.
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

# Uninstall path: disable + remove the units, then reload.
if [[ "${1:-}" == "--uninstall" || "${1:-}" == "uninstall" ]]; then
    # The one checked uninstall (uninstall_units, scripts/lib/render-units.sh):
    # the manager must answer, a failed disable removes nothing, and a failed
    # step exits 1 instead of printing [ok] (HOS-595 review, round 25).
    source "$(dirname "$0")/lib/render-units.sh"
    uninstall_units "$DEST_DIR" hindsight-snapshot-offsite.timer -- hindsight-snapshot-offsite.service
    echo "  [ok] hindsight-snapshot-offsite.timer uninstalled."
    exit 0
fi

# Interpreter for the unit's ExecStart=, resolved by the one owner:
# explicit PYTHON wins, else the pinned .venv, else nothing. MEASURED 2026-09-06:
# seven installed units ran on /usr/bin/python3, whose numpy and pyyaml are
# luck rather than a contract, and everything they respawn through
# sys.executable inherited it.
source "$(dirname "$0")/lib/resolve-python.sh"
source "$(dirname "$0")/lib/render-units.sh"
PYTHON="$(resolve_python "$WORKSPACE")"
if [[ -z "$PYTHON" ]]; then
    echo "no $WORKSPACE/.venv/bin/python: run uv sync in $WORKSPACE" >&2
    exit 4
fi

# Unit timezone: resolved through the workspace resolver rather than read from
# the environment alone. HEADING_OS_TZ lives in the gitignored .env and is
# exported by nothing, so an environment-only read renders UTC on a machine
# whose timezone is correctly configured. An explicit HEADING_OS_TZ=X still wins.
# Invoked as a MODULE, from the workspace root. Running the file directly puts
# scripts/utils/ on sys.path[0], where operator.py shadows the stdlib operator
# that collections imports -- measured fatal on Python 3.12 (the service host)
# and silently fine on 3.11 (the laptop), so the || echo UTC fallback below was
# swallowing it as a plain "no timezone configured".
TZ_VALUE="${HEADING_OS_TZ:-$(cd "$WORKSPACE" && "$PYTHON" -m scripts.utils.paths tz || echo UTC)}"

TEMPLATE_DIR="$WORKSPACE/scripts/templates/systemd"

for unit in hindsight-snapshot-offsite.service hindsight-snapshot-offsite.timer; do
    if [[ ! -f "$TEMPLATE_DIR/$unit" ]]; then
        echo "Template not found: $TEMPLATE_DIR/$unit" >&2
        exit 3
    fi
done

mkdir -p "$DEST_DIR"

# Render both units through render_unit, which checks a timer's calendar
# before it replaces the live unit.
for unit in hindsight-snapshot-offsite.service hindsight-snapshot-offsite.timer; do
    render_unit "$TEMPLATE_DIR/$unit" "$DEST_DIR/$unit" \
        "$WORKSPACE" "$PYTHON" "$TZ_VALUE"
done

# Check the rendered calendar (it carries the timezone) before the reload
# and the enable; on a rejection the helper prints the drop-in and the
# remaining steps, and exits 6.
calendar_or_advise "$DEST_DIR/hindsight-snapshot-offsite.timer" "$TZ_VALUE" hindsight-snapshot-offsite.timer

systemctl --user daemon-reload
systemctl --user enable --now hindsight-snapshot-offsite.timer

# Load-bearing, never optional: nothing else holds the WSL session up (HOS-7,
# 2026-09-21), so without linger the timer is armed and never fires after an
# unattended reboot.
if ! loginctl show-user "$USER" 2>/dev/null | grep -q '^Linger=yes'; then
    loginctl enable-linger "$USER" 2>/dev/null \
        || echo "  [hint] run once for unattended boot: loginctl enable-linger $USER"
fi

echo "  [ok] systemd user timer installed and enabled: hindsight-snapshot-offsite.timer"
echo ""
echo "  Next fire:"
systemctl --user list-timers hindsight-snapshot-offsite.timer --no-pager || true
echo ""
echo "  Status:  systemctl --user status hindsight-snapshot-offsite.timer"
echo "  Logs:    journalctl --user -u hindsight-snapshot-offsite.service -f"
echo "  Status of the copy:  .venv/bin/python scripts/hindsight-snapshot-offsite.py status --remote"
echo "  Run one now:         .venv/bin/python scripts/hindsight-snapshot-offsite.py run"
echo "  Remove:  scripts/install-hindsight-snapshot-offsite-timer.sh --uninstall"
