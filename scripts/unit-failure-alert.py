#!/usr/bin/env python3
"""Alert once when a HEADING OS user unit fails (HOS-396), grouped (HOS-478).

Started by systemd through `OnFailure=unit-failure-alert@%n.service`, which
every service template but hindsight-pulse (it runs on another host) carries,
with the failed unit's name as the argument.
It reads the unit's result and its last journal lines, adds the update state
when the unit is `update-manager.service`, and raises one critical alert,
deduplicated per unit in `alerts.json` under the runtime store
`runtime:unit-failure-alert/state`:

- a unit with no entry is alerted;
- a oneshot unit is alerted again once its journal shows a successful run
  (`Finished <unit>`) since the last alert, which is a new failure;
- a daemon (any other `Type`) is alerted at most once per 60 minutes, so a
  crash loop sends one message an hour;
- any unit still failing 24 hours after its last alert is alerted again, the
  detail starting `still failing since <first_alert>`.

Queue, then the watchdog (HOS-478, bot audit 2026-12-04, rec 10, the operator's
10-minute grouping window). While the daemon watchdog's last pass is under
5 minutes old, the alert is not sent here: it is queued in `pending.json`
beside `alerts.json` (`scripts/utils/unit_failure_queue.py`), prints
`queued: <unit>` and exits 0, and the watchdog's next pass that finds the
oldest entry 8 minutes old sends every queued failure as ONE alert and writes
`alerts.json` for each. The watchdog's own failure (`daemon-watchdog.service`),
a watchdog with no recent pass, and a queue that could not be written are sent
directly here as before, so a first failure is delayed at most by the grouping
and never dropped. In the first two of those cases the run also sends whatever
the queue still holds (HOS-549), because no watchdog pass is there to send it.

A direct send writes the state only after Telegram accepted the message. A
failed send leaves it unchanged, prints `NOT SENT: <unit>` to stderr and exits
1, so the next failure tries again and this unit itself shows in `systemctl
--user --failed`. Its own template carries no `OnFailure=`, so a failing alert
run never starts another one.

No duplicate for a unit that reports its own failure (HOS-478):
`dashboard-telegram.service` is skipped when its `last-notice` reads
`failing <the day it exited>`; anything else, an unreadable notice included, is alerted.

Usage:
    .venv/bin/python scripts/unit-failure-alert.py example-job.service
    .venv/bin/python scripts/unit-failure-alert.py --dry-run example-job.service

`--dry-run` prints the exact message (or `would queue: <unit>: <summary>` when
it would be queued), applies the same dedup decision and writes `alerts.json`
as if the send succeeded; it never queues, drains or calls `alert()`.

Laptop presence (HOS-475): a unit on the external-resource list of
`scripts/utils/presence.py` (backup-pull, commitments, dashboard-telegram, the
hindsight units, inference-guard, the meeting units meeting-brief,
meeting-offload and meeting-process, ops-radar,
update-manager) passes the presence gate before it is sent or queued. Its
failure is held for the 30-minute grace after a sleep, shutdown or network loss
and sent later, labelled, if still failing; a failure its own script already
reported or holds is skipped (`suppressed`). Every other unit goes on as
above. Each run that is not a dry run also sends the held alerts whose grace
has ended.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Workspace import bootstrap (per development-standards.md)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.utils import presence  # noqa: E402
from scripts.utils.data_path import data_path, data_write_dir  # noqa: E402
from scripts.utils.secret_patterns import redact  # noqa: E402
from scripts.utils.unit_failure_queue import (  # noqa: E402
    WATCHDOG_FRESH_S, drain, enqueue, fit, load_alerts, save_alert,
)

SOURCE = "unit-failure-alert"
STATE_FILE = "alerts.json"
TIMEOUT_S = 10
JOURNAL_LINES = 5
MAX_ATTEMPTS = 3  # MAX_AUTO_RETRIES of scripts/utils/update_apply.py
DAEMON_REPEAT = timedelta(minutes=60)
STILL_FAILING = timedelta(hours=24)
UPDATE_UNIT = "update-manager.service"
# A systemd unit name; refuses anything an argument list could misread as an option.
UNIT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@:._\\-]*$")


# ============================================================
# Reading the unit
# ============================================================

def _run(cmd: list[str]) -> tuple[str | None, str]:
    """(stdout, "") on exit 0, else (None, reason). Never raises."""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return None, f"no answer in {TIMEOUT_S} s"
    except OSError as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if proc.returncode != 0:
        return None, f"exit {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:200]}"
    return proc.stdout, ""


def read_unit(unit: str) -> dict:
    """`Result`, `ExecMainStatus` and `Type` of `unit`, or `{"error": <reason>}`."""
    out, err = _run(["systemctl", "--user", "show", unit,
                     "-p", "Result", "-p", "ExecMainStatus", "-p", "Type"])
    if out is None:
        return {"error": err}
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def journal_tail(unit: str, n: int = JOURNAL_LINES) -> list[str] | str:
    """The last `n` journal lines of `unit`, redacted, or the reason they could not be read."""
    out, err = _run(["journalctl", "--user", "-u", unit, "-n", str(n), "--no-pager", "-o", "cat"])
    if out is None:
        return err
    return [redact(line) for line in out.splitlines() if line.strip()]


def finished_since(unit: str, since: datetime) -> bool:
    """True when the journal holds a `Finished <unit>` line since `since`; a failed read is False."""
    out, _err = _run(["journalctl", "--user", "-u", unit, "--since", f"@{int(since.timestamp())}",
                      "--no-pager", "-o", "cat"])
    if out is None:
        return False
    return any(line.startswith(f"Finished {unit}") for line in out.splitlines())


def update_lines(state: dict) -> list[str]:
    """One line per failed component, or per component when every one is `unknown`."""
    comps = state.get("components") or {}
    lines = []
    for name, e in comps.items():
        if e.get("status") != "failed":
            continue
        cur, latest, fails = e.get("current", ""), e.get("latest", ""), e.get("fail_count", 0)
        if fails >= MAX_ATTEMPTS:
            lines.append(f"{name}: stopped retrying after {MAX_ATTEMPTS} attempts, "
                         f"waits for a new version ({cur} -> {latest})")
        else:
            lines.append(f"{name}: apply failed ({cur} -> {latest}), attempt {fails}/{MAX_ATTEMPTS}")
    if comps and all(e.get("status") == "unknown" for e in comps.values()):
        for name, e in comps.items():
            if not e.get("latest"):
                lines.append(f"{name}: upstream not reached")
            if not e.get("current"):
                lines.append(f"{name}: installed version not read")
    return lines


def read_update_lines() -> list[str] | str:
    """`update_lines` over the `update-state` record, read-only, or the reason it could not be read."""
    try:
        path = data_path("update-state")
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        # DataPathError is a ValueError, as is JSONDecodeError.
        return f"{type(exc).__name__}: {exc}"
    if not isinstance(state, dict):
        return "the state is not a JSON object"
    return update_lines(state)


# ============================================================
# Dedup
# ============================================================

def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse(value: object) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def decide(unit: str, unit_type: str, entry: dict | None, now: datetime) -> tuple[str, bool, bool]:
    """(`"send"` or `"suppress"`, new_failure, still_failing) for one unit's dedup entry."""
    last = _parse((entry or {}).get("last_alert"))
    if entry is None or last is None:
        return "send", True, False
    if unit_type == "oneshot" and finished_since(unit, last):
        return "send", True, False
    if now - last >= STILL_FAILING:
        return "send", False, True
    if unit_type != "oneshot" and now - last >= DAEMON_REPEAT:
        return "send", False, False
    return "suppress", False, False


WATCHDOG_UNIT = "daemon-watchdog.service"
NOTICE_FILE = "last-notice"
# The units whose own script tells the operator about its failure (HOS-478).
SELF_REPORTING = ("dashboard-telegram.service",)
PORKBUN_NOTICE_S = 600


def self_reported(unit: str, exit_ts: datetime | None) -> bool:
    """True when `unit` reported this failure itself; anything unreadable is False."""
    if unit not in SELF_REPORTING:
        return False
    try:
        if exit_ts is None:
            result = presence._unit_result(unit)
            exit_ts = result[1] if result else None
        if exit_ts is None:
            return False
        if unit == "dashboard-telegram.service":
            path = data_path("runtime:dashboard-telegram/state") / NOTICE_FILE
        else:
            path = data_path("runtime:porkbun/state") / NOTICE_FILE
        notice = path.read_text(encoding="utf-8").strip()
        if unit == "dashboard-telegram.service":
            from scripts.utils.workspace import get_default_tz
            day = exit_ts.astimezone(get_default_tz()).strftime("%Y-%m-%d")
            return notice == f"failing {day}"
        mtime = path.stat().st_mtime
        return notice.startswith("failing ") and abs(mtime - exit_ts.timestamp()) <= PORKBUN_NOTICE_S
    except Exception as exc:  # noqa: BLE001 - unreadable means not skipped: alert
        print(f"{SOURCE}: own notice of {unit} not read ({type(exc).__name__}: {exc}); alerting",
              file=sys.stderr)
        return False


def watchdog_drains(unit: str, now: datetime) -> bool:
    """True when the watchdog's last pass is recent and `unit` is not the watchdog itself."""
    if unit == WATCHDOG_UNIT:
        return False
    try:
        age = presence.last_pass_age(now)
    except Exception as exc:  # noqa: BLE001 - presence unreadable: send directly
        print(f"{SOURCE}: watchdog pass not read ({type(exc).__name__}: {exc}); sending directly",
              file=sys.stderr)
        return False
    return age is not None and age < WATCHDOG_FRESH_S


# ============================================================
# Message
# ============================================================

def build_message(unit: str, info: dict, journal: list[str] | str,
                  updates: list[str] | str | None, still_since: str | None) -> tuple[str, str]:
    """(summary, detail) for `alert()`."""
    if "error" in info:
        summary = f"{unit} failed (not readable)"
        head = f"(not readable: {info['error']})"
    else:
        summary = f"{unit} failed ({info.get('Result') or 'unknown'})"
        head = f"type {info.get('Type') or 'unknown'}, exit status {info.get('ExecMainStatus') or 'unknown'}"
    lines = [f"still failing since {still_since}"] if still_since else []
    lines.append(head)
    if updates is not None:
        lines.append("updates:")
        lines += [f"(not readable: {updates})"] if isinstance(updates, str) else (updates or ["(no failed component)"])
    lines.append("last journal lines:")
    lines += [f"(not readable: {journal})"] if isinstance(journal, str) else (journal or ["(none)"])
    # The whole detail, not only the journal lines: a systemctl error or an
    # update-state value is redacted too before it leaves for Telegram.
    # Bounded like the grouped alert (HOS-478): Telegram refuses over 4096
    # characters, and a refused alert would be retried with the same text.
    return fit(summary, redact("\n".join(lines)))


# ============================================================
# Main
# ============================================================

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("unit", help="the failed unit, e.g. example-job.service")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the message and record the state; never send")
    args = parser.parse_args(argv)
    unit = args.unit
    if not UNIT_RE.match(unit):
        print(f"{SOURCE}: not a unit name: {unit!r}", file=sys.stderr)
        return 2

    now = datetime.now(timezone.utc)
    if not args.dry_run:
        try:
            for key, outcome in presence.release_due(now):
                print(f"held alert {key}: {outcome}")
        except Exception as exc:  # noqa: BLE001 - a failed release is retried by the next caller
            print(f"{SOURCE}: held alerts not released: {type(exc).__name__}: {exc}", file=sys.stderr)
    info = read_unit(unit)
    external = presence.is_external(unit)
    exit_ts = None
    if external:
        try:
            result = presence._unit_result(unit)
            exit_ts = result[1] if result else None
            marker = presence.script_alerted(unit, exit_ts)
        except Exception as exc:  # noqa: BLE001 - presence unreadable: alert as before
            print(f"{SOURCE}: presence not read ({type(exc).__name__}: {exc}); alerting as before",
                  file=sys.stderr)
            marker = None
        if marker is not None:
            print(f"suppressed: {unit} already reported by its own script "
                  f"({marker.get('state')}, failing since {marker.get('failed_since')})")
            return 0
    if self_reported(unit, exit_ts):
        print(f"suppressed: {unit} reported its own failure")
        return 0
    state_path = data_write_dir("runtime:unit-failure-alert/state") / STATE_FILE
    alerts = load_alerts(state_path)
    entry = alerts.get(unit) if isinstance(alerts.get(unit), dict) else None
    verdict, new_failure, still = decide(unit, info.get("Type", ""), entry, now)
    if verdict == "suppress":
        print(f"suppressed: {unit} alerted at {entry['last_alert']}")
        return 0

    updates = read_update_lines() if unit == UPDATE_UNIT else None
    summary, detail = build_message(unit, info, journal_tail(unit), updates,
                                    entry.get("first_alert") if still and entry else None)
    if external:
        try:
            if args.dry_run:
                # A dry run asks what the gate would do and writes no record, so it
                # can never queue a held alert that a later release really sends.
                gated, _window = presence.preview(unit, exit_ts or now, now)
            else:
                gated = presence.gate(unit, exit_ts or now, now, level="critical", summary=summary,
                                      detail=detail, source=SOURCE, channel="alert")
        except Exception as exc:  # noqa: BLE001 - presence unwritable: alert as before
            print(f"{SOURCE}: presence gate failed ({type(exc).__name__}: {exc}); alerting as before",
                  file=sys.stderr)
            gated = None
        if gated is not None and gated.outcome == "hold":
            print(f"{'would hold' if args.dry_run else 'held'}: {unit} until "
                  f"{gated.until.isoformat()} (laptop just came back)")
            return 0
        if gated is not None and gated.outcome == "suppress":
            print(f"suppressed: {unit} failure of {gated.record.get('failed_since')} already "
                  f"{gated.record.get('state')}")
            return 0
        if gated is not None and gated.label:
            summary = f"{summary} ({gated.label})"
    stamp = _iso(now)
    first = stamp if new_failure or not entry else entry.get("first_alert", stamp)
    queue = watchdog_drains(unit, now)
    if args.dry_run:
        if queue:
            print(f"would queue: {unit}: {summary}")
        else:
            print(f"HEADING OS alert ({SOURCE}): {summary}\n{detail}")
        sent = True
    else:
        # HOS-478: the watchdog sends queued failures as one alert; the drain
        # writes alerts.json. Not queued means sent here, as before.
        if queue and enqueue(unit, summary, detail, first, now):
            print(f"queued: {unit}")
            return 0
        from scripts.utils.alert import alert
        sent = alert("critical", summary, detail, source=SOURCE).get("telegram", False)
        if not queue:
            # HOS-549: this run sends directly because the watchdog is not
            # draining (no recent pass, or the failed unit is the watchdog). A
            # failure queued while it still passed has no other sender, so it
            # goes out here, through the same `alert`. A queue that cannot be
            # read or sent stays as it is and is said; it never changes this
            # run's own result.
            try:
                flushed = drain(
                    lambda s, d: bool(alert("critical", s, d, source=SOURCE).get("telegram")),
                    now, force=True)
                if flushed:
                    print(f"sent {flushed} queued failure(s) the watchdog had not sent")
            except Exception as exc:  # noqa: BLE001 - the queue stays for the next run
                print(f"{SOURCE}: queued failures not sent: {type(exc).__name__}: {exc}",
                      file=sys.stderr)
    if not sent:
        print(f"NOT SENT: {unit}", file=sys.stderr)
        return 1
    save_alert(state_path, unit, {"first_alert": first, "last_alert": stamp})
    return 0


if __name__ == "__main__":
    sys.exit(main())
