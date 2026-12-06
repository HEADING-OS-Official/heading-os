#!/usr/bin/env bash
# Install the weekly market pulse (HOS-442) as a systemd-user timer on Linux/WSL2.
#
# Usage:
#   scripts/install-market-pulse-timer.sh
#   scripts/install-market-pulse-timer.sh --uninstall                # remove the timer
#
# Renders scripts/templates/systemd/market-pulse.{service,timer} (substituting
# {{WORKSPACE}}, {{PYTHON}}, {{TZ}}) into ~/.config/systemd/user/, then enables the
# timer. It fires on Sundays at 09:00 in the configured timezone and runs
# `scripts/market-pulse.py run`, which searches the web for the competitors and
# segments named in the current-data and strategy records through proxy route 1,
# summarises them on the local model through the inference queue, and notifies the
# operator once.
# Opt-in: a fresh install does not run it.
#
# Copied from install-commitments-timer.sh, the reboot-surviving sibling.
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

# Unit timezone: HEADING_OS_TZ, else the workspace resolver, else UTC.
TZ_VALUE="$(resolve_unit_tz "$WORKSPACE" "$PYTHON")"

TEMPLATE_DIR="$WORKSPACE/scripts/templates/systemd"
DEST_DIR="$HOME/.config/systemd/user"

if ! command -v systemctl >/dev/null 2>&1; then
    echo "systemctl not found - systemd user units require systemd >= 226." >&2
    echo "On WSL2 enable systemd via /etc/wsl.conf:" >&2
    echo "  [boot]" >&2
    echo "  systemd=true" >&2
    exit 5
fi

# Uninstall path: disable the timer, stop a run in flight, remove the units, then reload.
if [[ "${1:-}" == "--uninstall" || "${1:-}" == "uninstall" ]]; then
    systemctl --user disable --now market-pulse.timer 2>/dev/null || true
    systemctl --user stop market-pulse.service 2>/dev/null || true
    rm -f "$DEST_DIR/market-pulse.service" "$DEST_DIR/market-pulse.timer"
    systemctl --user daemon-reload 2>/dev/null || true
    echo "  [ok] market-pulse.timer uninstalled."
    exit 0
fi

for unit in market-pulse.service market-pulse.timer; do
    if [[ ! -f "$TEMPLATE_DIR/$unit" ]]; then
        echo "Template not found: $TEMPLATE_DIR/$unit" >&2
        exit 3
    fi
done

mkdir -p "$DEST_DIR"

for unit in market-pulse.service market-pulse.timer; do
    render_unit "$TEMPLATE_DIR/$unit" "$DEST_DIR/$unit" \
        "$WORKSPACE" "$PYTHON" "$TZ_VALUE"
done

# Validate the calendar expression before enabling, rather than failing opaquely at enable.
if ! systemd-analyze calendar "Sun *-*-* 09:00:00 $TZ_VALUE" >/dev/null 2>&1; then
    echo "[warn] this systemd rejects the calendar expression 'Sun *-*-* 09:00:00 $TZ_VALUE'" >&2
    echo "       used by $DEST_DIR/market-pulse.timer; fix it there, then re-run." >&2
    exit 6
fi

systemctl --user daemon-reload
systemctl --user enable --now market-pulse.timer

# Load-bearing: without linger a user timer stays silent after an unattended
# reboot. Nothing else holds the WSL session up since HOS-7 (2026-09-21).
if ! loginctl show-user "$USER" 2>/dev/null | grep -q '^Linger=yes'; then
    loginctl enable-linger "$USER" 2>/dev/null \
        || echo "  [hint] run once for unattended boot: loginctl enable-linger $USER"
fi

echo "  [ok] systemd user timer installed and enabled: market-pulse.timer"
echo ""
echo "  Next fire:"
systemctl --user list-timers market-pulse.timer --no-pager || true
echo ""
echo "  Status:  systemctl --user status market-pulse.timer"
echo "  Logs:    journalctl --user -u market-pulse.service -f"
echo "  Test:    .venv/bin/python scripts/market-pulse.py run --dry-run"
echo "  Remove:  scripts/install-market-pulse-timer.sh --uninstall"
