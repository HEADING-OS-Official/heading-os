"""The unit-failure queue: failures grouped into one alert within 10 minutes (HOS-478).

Bot audit 2026-12-04, recommendation 10, approved by the operator the same day
with the decision that a 10-minute grouping window still meets "at once" (M004
item 3). Six units failing within 23 minutes used to send six messages; now
`scripts/unit-failure-alert.py` QUEUES each failure here while the daemon
watchdog is running, and the watchdog, which already runs a pass every two
minutes and sends alerts, DRAINS the queue on its own pass: once the
oldest entry is `DRAIN_AGE_S` old, every queued entry goes out as one alert.
With a two-minute pass the oldest failure waits at most 10 minutes. When the
watchdog is not running, the unit-failure alert sends directly as before, so a
first failure alert is delayed at most by the grouping and never dropped.

One more drain since HOS-549: an alert run that sends directly because no
watchdog pass is recent (or because the failed unit is the watchdog) also
sends whatever is still queued, `drain(..., force=True)`. Before that, a
failure queued shortly before the watchdog stopped waited, unseen, until a
watchdog pass ran again. What is left: with the watchdog stopped and no
further unit failing, no process runs that could send a queued entry.

State, under the runtime address `runtime:unit-failure-alert/state`:

- `pending.json`: a dict keyed by unit, `{"unit", "summary", "detail", "at",
  "first_alert"}`, `at` being the first queued failure (a second failure of the
  same unit replaces summary and detail and keeps `at` and `first_alert`);
- `alerts.json`: the per-unit dedup state `load_alerts` and `save_alert` keep
  (moved here unchanged from `scripts/unit-failure-alert.py`), written by the
  drain for every unit it sent.

`pending.json` is read and written only under `file_lock` on the sidecar
`pending.json.lock`; a lock not held within its wait means nothing is read or
written (enqueue answers False, the caller sends directly; drain sends nothing
and the next pass retries).
"""
from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from scripts.utils.checkpoint_paths import file_lock
from scripts.utils.data_path import data_write_dir

logger = logging.getLogger("unit_failure_queue")

SOURCE = "unit-failure-alert"
ALERTS_FILE = "alerts.json"
PENDING_FILE = "pending.json"

GROUP_WINDOW_S = 600     # the operator's 10-minute grouping window
DRAIN_AGE_S = 480        # plus one 2-minute watchdog pass stays within the window
WATCHDOG_FRESH_S = 300   # a watchdog pass this recent means the watchdog drains
TEXT_BUDGET = 3500       # Telegram allows 4096; alert() adds a header and applies no limit
SUMMARY_BUDGET = 400     # the summary's share of TEXT_BUDGET; the rest is the detail's


# ============================================================
# The dedup state (moved unchanged from scripts/unit-failure-alert.py)
# ============================================================

def load_alerts(path: Path) -> dict:
    """The dedup state, or `{}` when absent or unreadable (unreadable is said on stderr)."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"{SOURCE}: ignoring unreadable {path.name}: {exc}", file=sys.stderr)
        return {}
    return data if isinstance(data, dict) else {}


def save_alert(path: Path, unit: str, entry: dict) -> None:
    """Record `entry` for `unit`: re-read the state, set the one key, write it atomically.

    Two alert units for two different units can fail together; each read the
    state before sending, so writing back that copy would drop the other's
    entry. The read-modify-write runs under `file_lock` on a sidecar
    `alerts.json.lock` (the state itself is replaced by `os.replace`), and the
    temporary file carries the process id. The dedup decision for one unit
    needs no lock: systemd never runs the same `unit-failure-alert@<unit>`
    instance twice at once.
    """
    with file_lock(path.with_name(path.name + ".lock"), label=SOURCE) as held:
        if not held:
            # Writing unlocked could drop another unit's entry; an unrecorded
            # alert only means the next failure of this unit alerts again.
            print(f"{SOURCE}: {path.name} lock not held; {unit} not recorded", file=sys.stderr)
            return
        data = load_alerts(path)
        data[unit] = entry
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)


# ============================================================
# The queue
# ============================================================

def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse(value: object) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _state_dir() -> Path:
    return data_write_dir("runtime:unit-failure-alert/state")


def _read_pending(path: Path) -> dict:
    """The queue; `{}` when absent. Raises on an unreadable file, so nothing overwrites it."""
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} is not a JSON object")
    return data


def _write_pending(path: Path, data: dict) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def enqueue(unit: str, summary: str, detail: str, first_alert: str, now: datetime) -> bool:
    """Queue one unit failure; True when written under the lock. Never raises.

    False (the lock not held, an unreadable queue, any error) tells the caller
    to send directly, so a failure that could not be queued is never lost.
    """
    try:
        path = _state_dir() / PENDING_FILE
        with file_lock(path.with_name(path.name + ".lock"), label=SOURCE) as held:
            if not held:
                logger.warning("unit_failure_queue: %s lock not held; %s not queued",
                               PENDING_FILE, unit)
                return False
            pending = _read_pending(path)
            old = pending.get(unit) if isinstance(pending.get(unit), dict) else None
            pending[unit] = {
                "unit": unit,
                "summary": summary,
                "detail": detail,
                "at": old.get("at", _iso(now)) if old else _iso(now),
                "first_alert": old.get("first_alert", first_alert) if old else first_alert,
            }
            _write_pending(path, pending)
            return True
    except Exception as exc:  # noqa: BLE001 - the caller sends directly on False
        logger.warning("unit_failure_queue: %s not queued: %s: %s",
                       unit, type(exc).__name__, exc)
        return False


def _cut(summary: str, detail: str) -> str:
    """`detail` cut so `summary` plus it stay within TEXT_BUDGET, with the cut marker.

    Empty when no room is left for any of the detail and its marker.
    """
    budget = TEXT_BUDGET - len(summary)
    if len(detail) <= max(budget, 0):
        return detail
    dropped = len(detail) - budget
    while True:
        marker = f"\n[cut: {dropped} characters dropped]"
        keep = budget - len(marker)
        if keep <= 0:
            return ""
        if len(detail) - keep == dropped:
            return detail[:keep] + marker
        dropped = len(detail) - keep


def fit(summary: str, detail: str) -> tuple[str, str]:
    """(summary, detail) bounded together by TEXT_BUDGET, the summary by SUMMARY_BUDGET.

    Telegram refuses a message over 4096 characters, and a refused alert is
    retried with the same text, so an unbounded one would never arrive.
    """
    if len(summary) > SUMMARY_BUDGET:
        summary = summary[:SUMMARY_BUDGET - 3] + "..."
    return summary, _cut(summary, detail)


def _units_summary(units: list[str]) -> str:
    """`N units failed: a, b, ...`, listing as many units as SUMMARY_BUDGET holds."""
    head = f"{len(units)} units failed: "
    for shown in range(len(units), 0, -1):
        rest = len(units) - shown
        text = head + ", ".join(units[:shown]) + (f" and {rest} more" if rest else "")
        if len(text) <= SUMMARY_BUDGET:
            return text
    return f"{head}{len(units)} units, names too long to list"


def build_message(entries: list[dict]) -> tuple[str, str]:
    """(summary, detail) for the queued entries, oldest first, bounded by `fit`."""
    if len(entries) == 1:
        return fit(str(entries[0].get("summary", "")), str(entries[0].get("detail", "")))
    units = [str(e.get("unit", "")) for e in entries]
    detail = "\n\n".join(f"== {e.get('unit', '')} ==\n{e.get('detail', '')}" for e in entries)
    return fit(_units_summary(units), detail)


def drain(send: Callable[[str, str], bool], now: datetime, *, force: bool = False) -> int:
    """Send every queued failure as one alert once the oldest is DRAIN_AGE_S old.

    With `force`, whatever is queued is sent now, whatever its age: for the
    alert script's direct send, which runs when no watchdog pass is recent, so
    nothing else would send these entries (HOS-549).

    Returns how many entries were sent, 0 when nothing was due, the lock was
    not held or `send` returned False (the entries stay for the next pass). The
    send runs while the lock is held, so no other drain can send them twice.
    Exceptions from `send` and from reading the queue propagate to the caller.
    """
    state = _state_dir()
    path = state / PENDING_FILE
    with file_lock(path.with_name(path.name + ".lock"), label=SOURCE) as held:
        if not held:
            logger.warning("unit_failure_queue: %s lock not held; not drained this pass",
                           PENDING_FILE)
            return 0
        pending = _read_pending(path)
        entries = [e for e in pending.values() if isinstance(e, dict)]
        if not entries:
            return 0

        def age(e: dict) -> float:
            at = _parse(e.get("at"))
            # An unreadable time counts as due: the loud direction.
            return float("inf") if at is None else (now - at).total_seconds()

        if not force and not any(age(e) >= DRAIN_AGE_S for e in entries):
            return 0
        entries.sort(key=age, reverse=True)
        summary, detail = build_message(entries)
        if not send(summary, detail):
            return 0
        sent_units = [str(e.get("unit", "")) for e in entries]
        for unit in sent_units:
            pending.pop(unit, None)
        _write_pending(path, pending)
        stamp = _iso(now)
        for e in entries:
            save_alert(state / ALERTS_FILE, str(e.get("unit", "")),
                       {"first_alert": e.get("first_alert") or stamp, "last_alert": stamp})
        return len(entries)
