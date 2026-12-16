#!/usr/bin/env bash
# Install the meeting loop (HOS-441) as two systemd-user timers on Linux/WSL2:
# meeting-brief and meeting-offload (HOS-464).
#
# Usage:
#   scripts/install-meeting-loop-timers.sh
#   scripts/install-meeting-loop-timers.sh --uninstall              # remove both timers
#
# Renders scripts/templates/systemd/meeting-{brief,offload}.{service,timer}
# (substituting {{WORKSPACE}}, {{PYTHON}}, {{TZ}}) into ~/.config/systemd/user/,
# then enables both timers. meeting-brief fires daily at 19:00 in the configured
# timezone and runs `scripts/meeting-loop.py brief`, which writes tomorrow's
# briefs for meetings with an external attendee, on the local model through the
# inference queue. meeting-offload fires every 15 minutes and runs
# `scripts/meeting-offload.py run`: new OBS recordings are transcribed and
# analysed on the AI server and the results collected into the meeting records.
# Neither sends anything to anyone. Opt-in: a fresh install does not run them.
#
# meeting-process (the laptop transcription timer) is retired (HOS-464): the
# install disables it and no longer installs it; its templates and unit files
# stay on disk.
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

DEST_DIR="$HOME/.config/systemd/user"
UNITS=(meeting-brief.service meeting-brief.timer meeting-offload.service meeting-offload.timer)

if ! command -v systemctl >/dev/null 2>&1; then
    echo "systemctl not found - systemd user units require systemd >= 226." >&2
    echo "On WSL2 enable systemd via /etc/wsl.conf:" >&2
    echo "  [boot]" >&2
    echo "  systemd=true" >&2
    exit 5
fi

# Uninstall path: disable the timers, stop a run in flight, remove the units, then reload.
if [[ "${1:-}" == "--uninstall" || "${1:-}" == "uninstall" ]]; then
    # The one checked uninstall (uninstall_units, scripts/lib/render-units.sh):
    # the manager must answer, a failed disable removes nothing, and a failed
    # step exits 1 instead of printing [ok] (HOS-595 review, round 25); the
    # retired meeting-process units come after the second --: disabled and
    # stopped, their files kept, as the installer keeps them and as the base
    # uninstall did (round 28).
    source "$(dirname "$0")/lib/render-units.sh"
    uninstall_units "$DEST_DIR" meeting-brief.timer meeting-offload.timer -- meeting-brief.service meeting-offload.service -- meeting-process.timer meeting-process.service
    echo "  [ok] meeting-brief.timer and meeting-offload.timer uninstalled."
    exit 0
fi

# Interpreter for the unit's ExecStart=, resolved by the one owner:
# explicit PYTHON wins, else the pinned .venv, else nothing.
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

for unit in "${UNITS[@]}"; do
    if [[ ! -f "$TEMPLATE_DIR/$unit" ]]; then
        echo "Template not found: $TEMPLATE_DIR/$unit" >&2
        exit 3
    fi
done

mkdir -p "$DEST_DIR"

for unit in "${UNITS[@]}"; do
    render_unit "$TEMPLATE_DIR/$unit" "$DEST_DIR/$unit" \
        "$WORKSPACE" "$PYTHON" "$TZ_VALUE"
done

# Retire the laptop transcription timer (HOS-464). A running transcription is
# never killed: the installer stops and asks for a re-run instead. Its unit
# files stay in place. Before the calendar checks, so a rejected calendar
# cannot leave it running beside the timers that replace it.
if [[ -f "$DEST_DIR/meeting-process.timer" ]]; then
    if systemctl --user is-active --quiet meeting-process.service; then
        echo "meeting-process.service is running; wait for it to finish, then re-run this installer" >&2
        exit 7
    fi
    # --no-reload: the new units are on disk and must not load before their
    # calendars pass the check below.
    # Checked: a failed disable stops the install with systemctl's answer
    # instead of printing [ok] (HOS-595 review, round 28).
    if ! retire_out="$(systemctl --user disable --no-reload --now meeting-process.timer 2>&1)"; then
        echo "  [fail] systemctl --user disable --no-reload --now meeting-process.timer: $retire_out" >&2
        echo "  Nothing was enabled; re-run once the timer can be disabled." >&2
        exit 1
    fi
    echo "  [ok] meeting-process.timer retired (disabled; its unit files are left in place)"
fi

# Check both rendered calendars before enabling; on a rejection the helper
# prints the drop-in and the remaining steps (both timers), and exits 6.
calendar_or_advise "$DEST_DIR/meeting-brief.timer" "$TZ_VALUE" meeting-brief.timer meeting-offload.timer
calendar_or_advise "$DEST_DIR/meeting-offload.timer" "$TZ_VALUE" meeting-brief.timer meeting-offload.timer

systemctl --user daemon-reload
systemctl --user enable --now meeting-brief.timer meeting-offload.timer

# Load-bearing: without linger a user timer stays silent after an unattended
# reboot. Nothing else holds the WSL session up since HOS-7 (2026-09-21).
if ! loginctl show-user "$USER" 2>/dev/null | grep -q '^Linger=yes'; then
    loginctl enable-linger "$USER" 2>/dev/null \
        || echo "  [hint] run once for unattended boot: loginctl enable-linger $USER"
fi

echo "  [ok] systemd user timers installed and enabled: meeting-brief.timer, meeting-offload.timer"
echo ""
echo "  Next fire:"
systemctl --user list-timers meeting-brief.timer meeting-offload.timer --no-pager || true
echo ""
echo "  Status:  systemctl --user status meeting-brief.timer meeting-offload.timer"
echo "  Logs:    journalctl --user -u meeting-brief.service -u meeting-offload.service -f"
echo "  Test:    .venv/bin/python scripts/meeting-loop.py brief --dry-run"
echo "           .venv/bin/python scripts/meeting-offload.py run --dry-run"
echo "  Remove:  scripts/install-meeting-loop-timers.sh --uninstall"
