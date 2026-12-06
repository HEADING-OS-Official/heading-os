#!/usr/bin/env python3
"""The morning outbox: routine bot lines that wait for the 08:00 dashboard file (HOS-479).

Seven routine lines used to arrive as seven separate messages from the
operator's own bot: the ops-radar nudge, the council-models nudge, due
reminders, the inference host answering again, "Weekly review draft ready",
the weekly market pulse and an Odin reflect proposal (bot audit 2026-12-04,
recommendation 12). Their senders now call `add`, and
`scripts/dashboard-telegram-notify.py` sends what waits here as part of its
08:00 run, in the caption of the dashboard file when it fits.

Failure lines never come here: every outage, refusal and failure notice keeps
its own direct send. A sender treats `add` returning False as "not queued" and
sends the line directly, as before.

Two kinds of entry, by what may happen to a line that misses today's package:

  * `late="direct"`: a line that belongs to today. Refused (False) once today's
    08:00 run has finished (`run_day` is today) or once the local hour is 9 or
    later, which means the 08:00 run did not happen (the laptop was asleep).
    The sender then sends it directly.
  * `late="next"`: a line that can wait. Always queued; it goes with the next
    08:00 package, which may be tomorrow's.

State: `morning-outbox.json` under the runtime address
`runtime:dashboard-telegram/state`,

    {"run_day": "<YYYY-MM-DD>" | null,
     "entries": [{"id": <uuid4 hex>, "source": <str>, "line": <str>,
                  "late": "direct" | "next", "at": <UTC ISO>,
                  "sent": <int, optional>}]}

`sent` appears only on an entry too long for one Telegram text message whose
first pieces went out and a later piece did not: it counts the characters of
the entry's package text (`- <line>`) already delivered, so the next run sends
only the rest and no delivered piece is sent twice (HOS-479 review round 1).

Every read-modify-write holds `file_lock` on the sidecar
`morning-outbox.json.lock`. `file_lock` does not raise on timeout; it yields
`held=False`, and nothing here proceeds unlocked: `add` returns False, the
other writers raise `OutboxLocked`. Writes are atomic (`.tmp` beside the file,
then `os.replace`). Dates and hours are in `HEADING_OS_TZ`.

Only writers create the directory (`data_write_dir`); `peek` reads without the
lock and creates nothing, for `--dry-run`.
"""
from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

STATE_FILE = "morning-outbox.json"
LOCK_SUFFIX = ".lock"
LATE_KINDS = ("direct", "next")
# The local hour from which a "direct" line no longer waits: the 08:00 run is
# over by then or did not happen.
DIRECT_CUTOFF_HOUR = 9


class OutboxLocked(Exception):
    """The outbox lock was not acquired; nothing was read or written."""


def _log(msg: str) -> None:
    print(f"[morning-outbox] {msg}", file=sys.stderr)


def _now() -> datetime:
    """Local time in HEADING_OS_TZ. The seam a verification harness replaces."""
    from scripts.utils.workspace import get_default_tz

    return datetime.now(get_default_tz())


def _state_path(create: bool) -> Path:
    from scripts.utils.data_path import data_path, data_write_dir

    if create:
        return data_write_dir("runtime:dashboard-telegram/state") / STATE_FILE
    return data_path("runtime:dashboard-telegram/state") / STATE_FILE


def _lock_path(path: Path) -> Path:
    return path.with_name(path.name + LOCK_SUFFIX)


def _read(path: Path) -> dict:
    """The state, or an empty one when the file is absent. Raises on a corrupt file."""
    if not path.is_file():
        return {"run_day": None, "entries": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("entries", []), list):
        raise ValueError(f"{path.name} is not an outbox record")
    entries = [e for e in data.get("entries", []) if isinstance(e, dict) and e.get("id")]
    run_day = data.get("run_day")
    return {"run_day": run_day if isinstance(run_day, str) else None, "entries": entries}


def _write(path: Path, state: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _ordered(entries: list[dict]) -> list[dict]:
    return sorted(entries, key=lambda e: str(e.get("at", "")))


def add(source: str, line: str, *, late: str) -> bool:
    """Queue `line` for the next 08:00 package. True when queued; never raises.

    False, with nothing written, when the lock is not held, on any error, or
    when `late == "direct"` and today's run has finished or the local hour is
    9 or later. The caller then sends the line directly.
    """
    from scripts.utils.checkpoint_paths import file_lock

    try:
        if late not in LATE_KINDS:
            raise ValueError(f"late must be one of {LATE_KINDS}, not {late!r}")
        now = _now()
        today = now.strftime("%Y-%m-%d")
        path = _state_path(create=True)
        with file_lock(_lock_path(path), label="morning-outbox") as held:
            if not held:
                _log(f"lock not held; {source} line not queued")
                return False
            state = _read(path)
            if late == "direct" and (state["run_day"] == today or now.hour >= DIRECT_CUTOFF_HOUR):
                _log(f"{source}: today's package has gone or was missed; line not queued")
                return False
            state["entries"].append({
                "id": uuid.uuid4().hex,
                "source": source,
                "line": line,
                "late": late,
                "at": datetime.now(timezone.utc).isoformat(),
            })
            _write(path, state)
        return True
    except Exception as exc:  # noqa: BLE001 - never raises: the caller sends directly
        _log(f"{source} line not queued ({type(exc).__name__}: {exc})")
        return False


def pending() -> list[dict]:
    """Every entry, in `at` order, read under the lock. Raises `OutboxLocked` when not held."""
    from scripts.utils.checkpoint_paths import file_lock

    path = _state_path(create=True)
    with file_lock(_lock_path(path), label="morning-outbox") as held:
        if not held:
            raise OutboxLocked("morning outbox lock not held; pending not read")
        return _ordered(_read(path)["entries"])


def delivered(ids: list[str], progress: dict[str, int] | None = None) -> None:
    """Remove exactly the entries with these ids, and record `progress`.

    `progress` maps the id of a split entry that went out only in part to the
    characters of its package text now delivered; that entry stays, with
    `sent` set. Raises `OutboxLocked` when not held.
    """
    from scripts.utils.checkpoint_paths import file_lock

    wanted = set(ids)
    partial = {k: v for k, v in (progress or {}).items() if k not in wanted}
    if not wanted and not partial:
        return
    path = _state_path(create=True)
    with file_lock(_lock_path(path), label="morning-outbox") as held:
        if not held:
            raise OutboxLocked("morning outbox lock not held; delivered entries not removed")
        state = _read(path)
        state["entries"] = [e for e in state["entries"] if e.get("id") not in wanted]
        for entry in state["entries"]:
            if entry.get("id") in partial:
                entry["sent"] = partial[entry["id"]]
        _write(path, state)


def mark_run(day: str) -> None:
    """Record that the 08:00 run of `day` has finished. Raises `OutboxLocked` when not held."""
    from scripts.utils.checkpoint_paths import file_lock

    path = _state_path(create=True)
    with file_lock(_lock_path(path), label="morning-outbox") as held:
        if not held:
            raise OutboxLocked("morning outbox lock not held; run day not recorded")
        state = _read(path)
        state["run_day"] = day
        _write(path, state)


def peek() -> list[dict]:
    """The entries, in `at` order, read without the lock and creating nothing (`--dry-run`)."""
    path = _state_path(create=False)
    return _ordered(_read(path)["entries"])
