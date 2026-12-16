#!/usr/bin/env bash
# Install the nightly router-accuracy trend runner as a systemd-user timer on Linux/WSL2.
#
# Usage:
#   scripts/install-router-accuracy-timer.sh
#   HEADING_OS_TZ=America/New_York scripts/install-router-accuracy-timer.sh   # pin a TZ
#   scripts/install-router-accuracy-timer.sh --uninstall                # remove the timer
#
# Renders scripts/templates/systemd/router-accuracy.{service,timer} (substituting
# {{WORKSPACE}}, {{PYTHON}}, {{TZ}}) into ~/.config/systemd/user/, then enables the
# nightly timer. The timer fires 03:00 in the configured timezone (HEADING_OS_TZ,
# default UTC) and runs scripts/router-accuracy-nightly.py, which writes a dated
# artifact + a trend.jsonl line into the DATA overlay. The 03:00 slot was chosen to
# sit after a 02:00 sibling that has since been retired; nothing now competes for it.
# The runner no longer skips on the SENSITIVE_MODE default: it proves its own payload
# with scripts/utils/egress_proof.py and records a typed refusal when the proof
# refuses. A DECLARED sensitivity still stops it outright. A > 10-point single-skill
# drop is surfaced separately by the ops-radar router_accuracy signal on the ops-radar
# timer, not here.
#
# This is a STANDALONE installer mirroring install-ops-radar-timer.sh's template+sed
# render convention. The timezone is read from the environment (no hardcoded locale),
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

# Uninstall path: disable + remove the units, then reload.
if [[ "${1:-}" == "--uninstall" || "${1:-}" == "uninstall" ]]; then
    # The one checked uninstall (uninstall_units, scripts/lib/render-units.sh):
    # the manager must answer, a failed disable removes nothing, and a failed
    # step exits 1 instead of printing [ok] (HOS-595 review, round 25).
    source "$(dirname "$0")/lib/render-units.sh"
    uninstall_units "$DEST_DIR" router-accuracy.timer -- router-accuracy.service
    echo "  [ok] router-accuracy.timer uninstalled."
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

# Unit timezone: HEADING_OS_TZ, else the workspace resolver, else UTC.
TZ_VALUE="$(resolve_unit_tz "$WORKSPACE" "$PYTHON")"

TEMPLATE_DIR="$WORKSPACE/scripts/templates/systemd"

for unit in router-accuracy.service router-accuracy.timer; do
    if [[ ! -f "$TEMPLATE_DIR/$unit" ]]; then
        echo "Template not found: $TEMPLATE_DIR/$unit" >&2
        exit 3
    fi
done

mkdir -p "$DEST_DIR"

for unit in router-accuracy.service router-accuracy.timer; do
    render_unit "$TEMPLATE_DIR/$unit" "$DEST_DIR/$unit" \
        "$WORKSPACE" "$PYTHON" "$TZ_VALUE"
done

# Check the rendered calendar before enabling; on a rejection the helper
# prints the drop-in and the remaining steps, and exits 6.
calendar_or_advise "$DEST_DIR/router-accuracy.timer" "$TZ_VALUE" router-accuracy.timer

systemctl --user daemon-reload
systemctl --user enable --now router-accuracy.timer

# Load-bearing: without linger a user timer stays silent after an unattended
# reboot. Nothing else holds the WSL session up since HOS-7 (2026-09-21).
if ! loginctl show-user "$USER" 2>/dev/null | grep -q '^Linger=yes'; then
    loginctl enable-linger "$USER" 2>/dev/null \
        || echo "  [hint] run once for unattended boot: loginctl enable-linger $USER"
fi

echo "  [ok] systemd user timer installed and enabled: router-accuracy.timer"
echo ""
echo "  Next fire:"
systemctl --user list-timers router-accuracy.timer --no-pager || true
echo ""
echo "  Status:  systemctl --user status router-accuracy.timer"
echo "  Logs:    journalctl --user -u router-accuracy.service -f"
echo "  Test:    python3 scripts/router-accuracy-nightly.py --dry-run"
echo "  Remove:  scripts/install-router-accuracy-timer.sh --uninstall"
