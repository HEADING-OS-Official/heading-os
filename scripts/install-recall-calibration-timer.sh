#!/usr/bin/env bash
# Install the weekly recall-threshold calibration as a systemd-user timer on Linux/WSL2.
#
# Usage:
#   scripts/install-recall-calibration-timer.sh
#   HEADING_OS_TZ=America/New_York scripts/install-recall-calibration-timer.sh   # pin a TZ
#   scripts/install-recall-calibration-timer.sh --uninstall                      # remove it
#
# Renders scripts/templates/systemd/recall-calibration.{service,timer} (substituting
# {{WORKSPACE}}, {{PYTHON}}, {{TZ}}) into ~/.config/systemd/user/, then enables the
# weekly timer. It fires Sunday 04:20 in the configured timezone (HEADING_OS_TZ,
# default UTC) and runs `scripts/recall-calibration.py check`, which prices the
# confidence cut on both sides against a fixed gold set and a set of nonsense
# controls, writes a dated record plus a trend line into the DATA overlay, and
# adopts a new cut ONLY inside a bounded envelope: within 0.10 of the shipped
# value, and only when the candidate beats it on correct answers without costing
# any extra false confidence. Outside that it changes nothing and leaves a named
# proposal in `pending.json` for the operator.
#
# Why weekly rather than nightly: the input is the corpus, and the corpus moves
# on a scale of weeks (2,175 to 5,180 indexed files in thirty days, while the cut
# stayed where it was calibrated). A nightly run would spend six minutes of
# embedder time to watch a number that had not moved.
#
# This is a STANDALONE installer mirroring install-router-accuracy-timer.sh's
# template+sed render convention. The timezone is read from the environment (no
# hardcoded locale), so the templates carry no geographic signal and ship in the
# public engine.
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
    uninstall_units "$DEST_DIR" recall-calibration.timer -- recall-calibration.service
    echo "  [ok] recall-calibration.timer uninstalled."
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

for unit in recall-calibration.service recall-calibration.timer; do
    if [[ ! -f "$TEMPLATE_DIR/$unit" ]]; then
        echo "Template not found: $TEMPLATE_DIR/$unit" >&2
        exit 3
    fi
done

mkdir -p "$DEST_DIR"

# Render both units through render_unit, which checks a timer's calendar
# before it replaces the live unit.
for unit in recall-calibration.service recall-calibration.timer; do
    render_unit "$TEMPLATE_DIR/$unit" "$DEST_DIR/$unit" \
        "$WORKSPACE" "$PYTHON" "$TZ_VALUE"
done

# Check the rendered calendar before enabling; on a rejection the helper
# prints the drop-in and the remaining steps, and exits 6.
calendar_or_advise "$DEST_DIR/recall-calibration.timer" "$TZ_VALUE" recall-calibration.timer

systemctl --user daemon-reload
systemctl --user enable --now recall-calibration.timer

# Load-bearing, never optional: nothing else holds the WSL session up (HOS-7,
# 2026-09-21), so without linger the timer is armed and never fires after an
# unattended reboot.
if ! loginctl show-user "$USER" 2>/dev/null | grep -q '^Linger=yes'; then
    loginctl enable-linger "$USER" 2>/dev/null \
        || echo "  [hint] run once for unattended boot: loginctl enable-linger $USER"
fi

echo "  [ok] systemd user timer installed and enabled: recall-calibration.timer"
echo ""
echo "  Next fire:"
systemctl --user list-timers recall-calibration.timer --no-pager || true
echo ""
echo "  Status:  systemctl --user status recall-calibration.timer"
echo "  Logs:    journalctl --user -u recall-calibration.service -f"
echo "  Test:    python3 scripts/recall-calibration.py measure --dry-run"
echo "  Remove:  scripts/install-recall-calibration-timer.sh --uninstall"
