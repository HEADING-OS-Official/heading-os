#!/usr/bin/env bash
# Install the Odin cadence reminder as a systemd-user timer on Linux/WSL2.
#
# Usage:
#   scripts/install-odin-cadence-timer.sh
#   HEADING_OS_TZ=America/New_York scripts/install-odin-cadence-timer.sh   # pin a TZ
#
# Renders scripts/templates/systemd/odin-cadence.{service,timer} (substituting
# {{WORKSPACE}}, {{PYTHON}}, {{TZ}}) into ~/.config/systemd/user/ and does NOT
# enable the weekly timer: it is retired (see the RETIRED note at the bottom),
# because ops-radar carries the Odin collect/reflect signal in its daily push. A
# stale enabled instance from an older install is disabled.
#
# This is a STANDALONE installer. It deliberately does NOT extend the shared
# scripts/install-daemon-service.sh (which is .service-only) -- it mirrors that
# script's template+sed render convention so the pattern is honoured, not
# reinvented. The timezone is read from the environment (no hardcoded locale), so
# the templates carry no geographic signal and ship in the public engine.
#
# No `loginctl enable-linger` here: this installer enables no timer.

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
for unit in odin-cadence.service odin-cadence.timer; do
    if [[ ! -f "$TEMPLATE_DIR/$unit" ]]; then
        echo "Template not found: $TEMPLATE_DIR/$unit" >&2
        exit 3
    fi
done

mkdir -p "$DEST_DIR"

for unit in odin-cadence.service odin-cadence.timer; do
    render_unit "$TEMPLATE_DIR/$unit" "$DEST_DIR/$unit" \
        "$WORKSPACE" "$PYTHON" "$TZ_VALUE"
done

# RETIRED (ops-radar Decision 2): the standalone weekly Odin Telegram push is no
# longer enabled. ops-radar folds the Odin collect/reflect signal into its daily
# exception-driven push, so enabling this timer too would double-ping Telegram.
# The unit files are still rendered above (harmless, and odin-cadence.py compute +
# its /prime line stay intact); we just do not enable the timer. If a stale enabled
# instance exists from a prior install, disable it.
#
# The rendered calendar is checked FIRST, while the unit is still where
# render_unit left it: a timer installed by `systemctl --user link` is rendered
# onto the file the link points at and the link is kept, and the disable below
# removes such a link (systemctl(1) for systemd 255, not measured here), so a
# check after it read a missing path and died under set -e with no message of
# its own (HOS-595 review, round 29); the check runs in a subshell
# whose exit is kept: no timer is named, so on a rejection the helper advises
# the drop-in alone, never an enable, and exits 6; that exit is taken only
# after the disable, so a rejected calendar still cannot leave a stale instance
# enabled.
set +e
(set -e; calendar_or_advise "$DEST_DIR/odin-cadence.timer" "$TZ_VALUE")
calendar_rc=$?
set -e

# --no-reload: no reload may load the new units before their calendar passed,
# or a rejected expression would replace the working schedule at once.
# Checked: a failed disable stops here with systemctl's answer instead of
# printing [ok] below. Asked only when the unit is on disk (a file, or a link,
# dangling included): a first install whose calendar was rejected has none
# (HOS-595 review, round 28).
retired_timer="$DEST_DIR/odin-cadence.timer"
if [[ -f "$retired_timer" || -L "$retired_timer" ]]; then
    if ! retire_out="$(systemctl --user disable --no-reload --now odin-cadence.timer 2>&1)"; then
        echo "  [fail] systemctl --user disable --no-reload --now odin-cadence.timer: $retire_out" >&2
        exit 1
    fi
fi
if ((calendar_rc)); then
    exit "$calendar_rc"
fi

systemctl --user daemon-reload

echo "  [ok] odin-cadence units rendered; weekly timer RETIRED (folded into ops-radar)."
echo "       Install the replacement: scripts/install-ops-radar-timer.sh"
echo ""
echo "  odin-cadence.py compute + its /prime line remain active (reused by ops-radar)."
echo "  Status:  systemctl --user list-timers ops-radar.timer --no-pager"
