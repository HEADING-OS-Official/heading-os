#!/usr/bin/env bash
# Install the Hindsight health check (scripts/hindsight-health.py) as a systemd-user timer on Linux/WSL2.
#
# Usage:
#   scripts/install-hindsight-health-timer.sh
#   HEADING_OS_TZ=Europe/Berlin scripts/install-hindsight-health-timer.sh   # pin a TZ
#   scripts/install-hindsight-health-timer.sh --uninstall                 # remove the timer
#
# Renders scripts/templates/systemd/hindsight-health.{service,timer} (substituting
# {{WORKSPACE}}, {{PYTHON}}, {{TZ}}) into ~/.config/systemd/user/, then enables an
# HOURLY timer (and 10 minutes after the user manager starts, Persistent) that runs
# `scripts/hindsight-health.py check`: tunnel, web UI, backup age and a read-only
# server snapshot; the operator is told through his own sink only when the state changes.
#
# Before installing, set HINDSIGHT_HEALTH_HOST, HINDSIGHT_HEALTH_UI_NAME and
# HINDSIGHT_BACKUP_DIR in .env, and run `hindsight-health.py show` once by hand.
# Operator approval for this timer: 2026-09-29, the Hindsight deployment plan v2
# (section 13, failure alerts), approved with his "Go" that day.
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
    uninstall_units "$DEST_DIR" hindsight-health.timer -- hindsight-health.service
    echo "  [ok] hindsight-health.timer uninstalled."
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

for unit in hindsight-health.service hindsight-health.timer; do
    if [[ ! -f "$TEMPLATE_DIR/$unit" ]]; then
        echo "Template not found: $TEMPLATE_DIR/$unit" >&2
        exit 3
    fi
done

mkdir -p "$DEST_DIR"

# Render both units through the shared render_unit, which checks the timer's
# calendar before it replaces the live unit (HOS-595 review, round 17: this
# installer wrote its timer with its own sed, unchecked).
for unit in hindsight-health.service hindsight-health.timer; do
    render_unit "$TEMPLATE_DIR/$unit" "$DEST_DIR/$unit" \
        "$WORKSPACE" "$PYTHON" "$TZ_VALUE"
done

calendar_or_advise "$DEST_DIR/hindsight-health.timer" "$TZ_VALUE" hindsight-health.timer

systemctl --user daemon-reload
systemctl --user enable --now hindsight-health.timer

# Load-bearing, never optional: nothing else holds the WSL session up (HOS-7,
# 2026-09-21), so without linger the timer is armed and never fires after an
# unattended reboot.
if ! loginctl show-user "$USER" 2>/dev/null | grep -q '^Linger=yes'; then
    loginctl enable-linger "$USER" 2>/dev/null \
        || echo "  [hint] run once for unattended boot: loginctl enable-linger $USER"
fi

echo "  [ok] systemd user timer installed and enabled: hindsight-health.timer"
echo ""
echo "  Next fire:"
systemctl --user list-timers hindsight-health.timer --no-pager || true
echo ""
echo "  Status:  systemctl --user status hindsight-health.timer"
echo "  Logs:    journalctl --user -u hindsight-health.service -f"
echo "  Test:    .venv/bin/python scripts/hindsight-health.py check   (same as one timer run)"
echo "  Remove:  scripts/install-hindsight-health-timer.sh --uninstall"
