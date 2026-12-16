#!/usr/bin/env bash
# Install the session-transcript cleanup as a systemd-user timer on Linux/WSL2.
#
# Usage:
#   scripts/install-prune-transcripts-timer.sh
#   HEADING_OS_TZ=America/New_York scripts/install-prune-transcripts-timer.sh
#   PYTHON=/path/to/python scripts/install-prune-transcripts-timer.sh
#
# Renders scripts/templates/systemd/prune-transcripts.{service,timer} into
# ~/.config/systemd/user/ and enables a DAILY timer at 03:40 that runs
# `scripts/prune-transcripts.py --apply`.
#
# Deletes files: a top-level session transcript older than 90 days, and only
# after its archive copy decompressed to the same sha256. It never touches the
# archive. Opt-in: the operator installs it.
#
# Look before installing: `python scripts/prune-transcripts.py` is a dry run
# that lists what the first timer run would delete and what it would keep.
#
# A run that keeps an old transcript (no archive copy, a damaged copy, a copy
# that differs) exits 1, and the unit's failure alert reports it. That is the
# intended signal, not a fault of the timer.
#
# This mirrors scripts/install-archive-transcripts-timer.sh (same template+sed
# render convention). It defaults PYTHON to the workspace .venv interpreter: the
# script imports the workspace package chain and a systemd unit does not inherit
# the interactive shell profile, so the venv python must be named explicitly.
#
# For unattended boot:  loginctl enable-linger "$USER"  (done automatically below)

set -euo pipefail

# HELM only. The systemd unit templates substitute the workspace path into
# WorkingDirectory= and ExecStart=, so running this from a YARD worktree
# points a LIVE daemon at a checkout that is deleted two days later.
source "$(dirname "$0")/lib/require-main-clone.sh"
require_main_clone

WORKSPACE="$(cd "$(dirname "$0")/.." && pwd)"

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
DEST_DIR="$HOME/.config/systemd/user"

if ! command -v systemctl >/dev/null 2>&1; then
    echo "systemctl not found - systemd user units require systemd >= 226." >&2
    echo "On WSL2 enable systemd via /etc/wsl.conf:" >&2
    echo "  [boot]" >&2
    echo "  systemd=true" >&2
    exit 5
fi

# Check the interpreter can reach the workspace package chain before wiring a
# timer that would otherwise fail into journald every night.
if ! "$PYTHON" -c "import sys; sys.path.insert(0, '$WORKSPACE'); import scripts.utils.workspace" >/dev/null 2>&1; then
    echo "[error] $PYTHON cannot import scripts.utils.workspace -- the cleanup run will fail." >&2
    echo "        Point PYTHON at the workspace .venv." >&2
    exit 7
fi

# The archive lives in the DATA overlay. Without one there is no copy to check
# a transcript against, the script refuses with exit 2 and deletes nothing.
# Warn rather than block, as the archive installer does.
if ! "$PYTHON" -c "
import sys; sys.path.insert(0, '$WORKSPACE')
from scripts.utils.workspace import get_data_root
raise SystemExit(0 if get_data_root().is_dir() else 1)
" >/dev/null 2>&1; then
    echo "  [warn] the DATA overlay is not present -- the timer installs, but each" >&2
    echo "         run will refuse, delete nothing and raise the failure alert." >&2
fi

for unit in prune-transcripts.service prune-transcripts.timer; do
    if [[ ! -f "$TEMPLATE_DIR/$unit" ]]; then
        echo "Template not found: $TEMPLATE_DIR/$unit" >&2
        exit 3
    fi
done

mkdir -p "$DEST_DIR"

for unit in prune-transcripts.service prune-transcripts.timer; do
    render_unit "$TEMPLATE_DIR/$unit" "$DEST_DIR/$unit" \
        "$WORKSPACE" "$PYTHON" "$TZ_VALUE"
done

# Check the rendered calendar before enabling; on a rejection the helper
# prints the drop-in and the remaining steps, and exits 6.
calendar_or_advise "$DEST_DIR/prune-transcripts.timer" "$TZ_VALUE" prune-transcripts.timer

systemctl --user daemon-reload
systemctl --user enable --now prune-transcripts.timer

# Belt-and-braces for unattended firing after a reboot with no interactive login.
if ! loginctl show-user "$USER" 2>/dev/null | grep -q '^Linger=yes'; then
    loginctl enable-linger "$USER" 2>/dev/null \
        || echo "  [hint] run once for unattended boot: loginctl enable-linger $USER"
fi

echo "  [ok] systemd user timer installed and enabled: prune-transcripts.timer"
echo "       interpreter: ${PYTHON}"
echo "       status:  systemctl --user list-timers prune-transcripts.timer"
echo "       logs:    journalctl --user -u prune-transcripts.service -f"
echo "       dry run: ${PYTHON} ${WORKSPACE}/scripts/prune-transcripts.py"
echo "       run now: systemctl --user start prune-transcripts.service   (this DELETES)"
