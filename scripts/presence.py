#!/usr/bin/env python3
"""Was the laptop present? Ask the presence record (HOS-475).

The record is written by the daemon watchdog every pass and by the checks that
saw network failures; `scripts/utils/presence.py` explains how a stretch of time
is classified present, asleep, off, offline or unknown. Read-only, except that
`gate-check` is a dry run that writes nothing.

Usage:
    .venv/bin/python scripts/presence.py window "2026-12-04 08:50" "2026-12-04 10:00"
    .venv/bin/python scripts/presence.py window 2026-12-04T08:50 2026-12-04T10:00 --json
    .venv/bin/python scripts/presence.py recent --hours 6
    .venv/bin/python scripts/presence.py gate-check hindsight-tunnel "2026-12-04 09:40"

Times without a zone are read in the operator's zone (`HEADING_OS_TZ`).
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.utils import presence  # noqa: E402
from scripts.utils.colors import BOLD, GRAY, RED, RESET  # noqa: E402


def _when(text: str) -> datetime:
    t = datetime.fromisoformat(text.strip().replace(" ", "T", 1))
    return t if t.tzinfo else t.replace(tzinfo=presence._tz())


def _local(t: datetime) -> str:
    return t.astimezone(presence._tz()).strftime("%Y-%m-%d %H:%M:%S")


def _report(start: datetime, end: datetime, as_json: bool) -> int:
    windows = presence.intervals(start, end)
    minutes = dict.fromkeys(presence.KINDS, 0.0)
    for w in windows:
        minutes[w.kind] += w.minutes
    minutes = {k: round(v, 1) for k, v in minutes.items()}
    if as_json:
        print(json.dumps({
            "start": start.astimezone(timezone.utc).isoformat(),
            "end": end.astimezone(timezone.utc).isoformat(),
            "minutes": minutes,
            "windows": [{"kind": w.kind, "start": w.start.isoformat(), "end": w.end.isoformat(),
                         "minutes": round(w.minutes, 1)} for w in windows],
        }, indent=2))
        return 0
    zone = presence._zone_label()
    print(f"{BOLD}Laptop presence {_local(start)} to {_local(end)} ({zone}){RESET}")
    for kind in presence.KINDS:
        print(f"  {kind:<8} {minutes[kind]:>7.1f} min")
    for w in windows:
        print(f"  {GRAY}{_local(w.start)} to {_local(w.end)}  {w.kind}{RESET}")
    return 0


def cmd_window(args) -> int:
    start, end = _when(args.start), _when(args.end)
    if end <= start:
        print(f"{RED}presence: the end must come after the start{RESET}", file=sys.stderr)
        return 2
    return _report(start, end, args.json)


def cmd_recent(args) -> int:
    end = datetime.now(timezone.utc)
    return _report(end - timedelta(hours=args.hours), end, args.json)


def cmd_gate_check(args) -> int:
    """What `gate` would decide now, without writing a record."""
    now = datetime.now(timezone.utc)
    failed_since = _when(args.failed_since)
    name = presence.resource_name(args.resource)
    if not presence.is_external(name):
        print(f"{name}: send (not on the external-resource list)")
        return 0
    decision, window = presence.preview(name, failed_since, now)
    if decision.outcome == "suppress":
        rec = decision.record or {}
        print(f"{name}: suppress (this failure is already {rec.get('state')})")
    elif decision.outcome == "hold" and window is not None:
        print(f"{name}: hold until {_local(decision.until)} ({window.kind} {_local(window.start)}"
              f" to {_local(window.end)})")
    elif decision.label:
        print(f"{name}: {decision.outcome}: {decision.label}")
    else:
        print(f"{name}: {decision.outcome}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("window", help="present, asleep, off, offline and unknown minutes between two times")
    p.add_argument("start")
    p.add_argument("end")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_window)
    p = sub.add_parser("recent", help="the same for the last N hours")
    p.add_argument("--hours", type=float, default=24.0)
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_recent)
    p = sub.add_parser("gate-check", help="what the gate would decide now; writes nothing")
    p.add_argument("resource")
    p.add_argument("failed_since")
    p.set_defaults(fn=cmd_gate_check)
    args = parser.parse_args(argv)
    try:
        return args.fn(args)
    except ValueError as exc:
        print(f"{RED}presence: {exc}{RESET}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
