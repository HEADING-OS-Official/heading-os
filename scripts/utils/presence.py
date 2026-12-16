"""Laptop presence: when this machine was present, asleep, off or offline (HOS-475).

The laptop sleeps, shuts down and loses its network many times a week, and the
checks that judge a server or an external resource from it could not tell an
absent laptop from a broken resource. This module keeps one record of when the
laptop was there, and one gate every such check calls before it alerts.

The record, `presence.jsonl` under the runtime address `runtime:presence/state`,
is append-only and holds two kinds of line:

- `{"t", "kind": "pass", "boot_id", "boottime"}`, written by the daemon watchdog
  on every pass (every 2 minutes) through `record_pass`;
- `{"t", "kind": "net-fail", "resource", "host", "error"}`, written by a check
  that failed on a network error through `note_network_failure`.

How a stretch of time is classified (`intervals`, `classify`):

- **off**: between one boot's last journal entry and the next boot's first,
  from `journalctl --list-boots` (`boots`).
- **asleep**: two passes of one boot more than `RESUME_GAP_S` apart, where the
  boot clock advanced by less than half the wall gap (the VM was paused) AND the
  system journal holds no entry inside the gap (the second witness). A gap with
  journal entries, or one where the boot clock ran, is a watchdog gap and counts
  as present. MEASURED 2026-12-04 on WSL2: `CLOCK_BOOTTIME` and
  `time.monotonic()` both read 11,753 s while 33,596 s of wall time had passed
  in the boot, and the journal's two gaps of that boot (2,015 s and 20,036 s)
  are the difference: both clocks pause while Windows sleeps. So the gap length
  is the wall-clock gap (a negative one counts as zero) and the boot clock is
  the witness that the VM ran; passes are ordered by (boot, boottime).
- **offline**: laptop-side network errors (name resolution failed, network or
  host unreachable) on at least two distinct hostnames within one 120-second
  cycle. A timeout, a refused connection or an HTTP 5xx never counts: the
  memory server alone can produce several of those in one cycle. No address is
  probed for this; the evidence is what the checks already saw.
- **present** where passes run normally; **unknown** where there is no data.

The gate, `gate(resource, failed_since, now)`, returns one of four outcomes:
`suppress` (this failure already has a held or sent record), `hold` (the
failure began in or after the latest absence and its 30-minute grace,
`RESUME_GRACE_S`, has not ended, while the watchdog's last pass is under 5
minutes old), `send-labelled` (the laptop is still offline, the failure began
during an absence or its grace but may not be held, or the watchdog is stale)
or `send`. Only an absence that has ended starts a grace. `preview` answers the
same without writing, for a dry run. Only the
resources in `EXTERNAL_RESOURCES` are gated; every other one is `send`. Every
outcome on a listed resource writes a record in `held-alerts.json`, which is
both the hold queue and the marker that one failure was already reported. A
`held-alerts.json` or `failing.json` that cannot be read is moved into
`.quarantine/` beside it and a fresh one is started; a failure met at that
moment is sent at once. `release_due(now)` sends every held record past its
deadline that is still failing, labelled with the absence, and marks the
resolved ones.

Every function here may raise; the callers (the watchdog, ops-radar, the
unit-failure alert and the checks) catch at the call site and log, so a broken
presence record never stops a check.
"""
from __future__ import annotations

import errno
import json
import logging
import os
import socket
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from scripts.utils.checkpoint_paths import file_lock
from scripts.utils.data_path import data_path, data_write_dir
from scripts.utils.quarantine import quarantine_file, quarantine_ref
from scripts.utils.timeparse import parse_iso
from scripts.watchdog_core import (RESUME_GAP_S, RESUME_GRACE_S, SystemdReader,
                                   SystemdUnreadable, parse_systemd_ts)

logger = logging.getLogger("x31c.presence")

STATE_ADDRESS = "runtime:presence/state"
RECORD_NAME = "presence.jsonl"
HELD_NAME = "held-alerts.json"
FAILING_NAME = "failing.json"

# The units and checks that reach a server or an external resource (the plan's
# Current State list, 2026-12-04). A resource name matches when it, or its part
# before ':', is listed. Everything else, the daemon watchdog included, is sent
# unchanged.
EXTERNAL_RESOURCES = frozenset({
    "backup-pull", "hindsight-health", "hindsight-sync", "hindsight-snapshot",
    "hindsight-snapshot-offsite", "hindsight-tunnel", "inference-guard",
    "ops-radar", "update-manager", "hindsight-capture-check",
    # HOS-478 (bot audit 2026-12-04, rec 13): these reach a server too.
    "dashboard-telegram", "commitments",
    "meeting-brief", "meeting-offload", "meeting-process",
})

WATCHDOG_STALE_S = 5 * 60      # no hold while the watchdog's last pass is this old
CYCLE_S = 120                  # one watchdog cycle; the offline correlation window
UNIT_MARKER_S = 10 * 60        # a script's record this close to a unit's exit is the same failure
VM_RAN_FRACTION = 0.5          # boot clock advanced at least this share of a wall gap: the VM ran
JOURNAL_MARGIN_S = 60          # the journal witness looks inside the gap, this far from each edge
GATE_LOOKBACK = timedelta(days=1)
SUBPROCESS_TIMEOUT_S = 10
TUNNEL_ALIAS = "hindsight-tunnel"   # the ssh alias the installed hindsight-tunnel unit runs

LAPTOP_SIDE_ERRORS = frozenset({"resolution", "net-unreach", "host-unreach"})
ERROR_CLASSES = LAPTOP_SIDE_ERRORS | {"timeout", "refused", "http-5xx"}
ABSENT_KINDS = ("asleep", "off", "offline")
KINDS = ("present", "asleep", "off", "offline", "unknown")


# ============================================================
# Small helpers
# ============================================================

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def _aware(t: datetime) -> datetime:
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def resource_name(resource: str) -> str:
    """A unit's base name: `backup-pull.service` and `backup-pull` are one resource."""
    return resource[:-len(".service")] if resource.endswith(".service") else resource


def is_external(resource: str) -> bool:
    name = resource_name(resource)
    return name in EXTERNAL_RESOURCES or name.split(":", 1)[0] in EXTERNAL_RESOURCES


def _state_dir(create: bool) -> Path:
    """The presence state directory; created only for a write."""
    if create:
        return data_write_dir("runtime:presence/state")
    return data_path("runtime:presence/state")


def _write_json_atomic(path: Path, data: dict) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _load_json(path: Path) -> dict | None:
    """The object in `path`, `{}` when absent, None when unreadable."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        logger.warning("presence: %s unreadable: %s", path.name, exc)
        return None
    return data if isinstance(data, dict) else None


def _tz():
    from scripts.utils.workspace import get_default_tz
    return get_default_tz()


def _hhmm(t: datetime) -> str:
    return t.astimezone(_tz()).strftime("%H:%M")


def _zone_label() -> str:
    key = getattr(_tz(), "key", "") or "UTC"
    return key.rsplit("/", 1)[-1].replace("_", " ")


# ============================================================
# The record
# ============================================================

def _boot_id() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip().replace("-", "")


def _boottime() -> float:
    import time
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def _append(record: dict) -> None:
    """One line, appended with a single write to a file opened O_APPEND."""
    path = _state_dir(create=True) / RECORD_NAME
    line = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def record_pass(now: datetime | None = None) -> None:
    """Append one watchdog pass. Raises on a write failure; the caller logs it."""
    now = _aware(now or _now())
    _append({"t": _iso(now), "kind": "pass", "boot_id": _boot_id(),
             "boottime": round(_boottime(), 3)})


def note_network_failure(resource: str, host: str, kind: str, now: datetime | None = None) -> None:
    """Append one network failure a check saw. `kind` is one of `ERROR_CLASSES`."""
    if kind not in ERROR_CLASSES:
        raise ValueError(f"unknown network error class {kind!r}")
    if not host:
        raise ValueError("a network failure needs the host it was reaching")
    now = _aware(now or _now())
    _append({"t": _iso(now), "kind": "net-fail", "resource": resource_name(resource),
             "host": host, "error": kind})


def read_records() -> list[dict]:
    """Every parseable line of the record, with `t` parsed into `_t`. Bad lines are skipped."""
    path = _state_dir(create=False) / RECORD_NAME
    if not path.exists():
        return []
    out, bad = [], 0
    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except ValueError:
                bad += 1
                continue
            t = parse_iso(rec.get("t")) if isinstance(rec, dict) else None
            if t is None:
                bad += 1
                continue
            rec["_t"] = t
            out.append(rec)
    if bad:
        logger.info("presence: skipped %d unreadable line(s) of %s", bad, RECORD_NAME)
    return out


def last_pass_age(now: datetime, records: list[dict] | None = None) -> float | None:
    """Seconds since the watchdog's last recorded pass, None when there is none."""
    records = read_records() if records is None else records
    passes = [r["_t"] for r in records if r.get("kind") == "pass"]
    return (now - max(passes)).total_seconds() if passes else None


# ============================================================
# Error classes and hosts, for the callers
# ============================================================

_TEXT_CLASSES = (
    ("could not resolve hostname", "resolution"),
    ("name or service not known", "resolution"),
    ("temporary failure in name resolution", "resolution"),
    ("no address associated with hostname", "resolution"),
    ("network is unreachable", "net-unreach"),
    ("no route to host", "host-unreach"),
    ("host is unreachable", "host-unreach"),
    ("connection refused", "refused"),
    ("timed out", "timeout"),
)


def classify_error(err) -> str | None:
    """The network error class of an exception or an error text, None when it is not one.

    Reads the exception type and errno first (a `URLError`'s `reason` is
    unwrapped), then ssh's and rsync's stderr wording.
    """
    if isinstance(err, BaseException):
        reason = getattr(err, "reason", None)
        if isinstance(reason, BaseException):
            found = classify_error(reason)
            if found:
                return found
        if isinstance(err, socket.gaierror):
            return "resolution"
        code = getattr(err, "errno", None)
        if code == errno.ENETUNREACH:
            return "net-unreach"
        if code == errno.EHOSTUNREACH:
            return "host-unreach"
        if code == errno.ECONNREFUSED or isinstance(err, ConnectionRefusedError):
            return "refused"
        if isinstance(err, TimeoutError) or code == errno.ETIMEDOUT:
            return "timeout"
        text = f"{err} {reason or ''}"
    else:
        text = str(err)
    low = text.lower()
    for needle, kind in _TEXT_CLASSES:
        if needle in low:
            return kind
    return None


_SSH_HOSTS: dict[str, str | None] = {}


def ssh_hostname(alias: str) -> str | None:
    """The `hostname` `ssh -G <alias>` resolves the alias to, cached per process; None if unread."""
    if alias in _SSH_HOSTS:
        return _SSH_HOSTS[alias]
    host = None
    try:
        proc = subprocess.run(["ssh", "-G", "--", alias], capture_output=True, text=True,
                              timeout=SUBPROCESS_TIMEOUT_S, check=False)
        if proc.returncode == 0:
            host = next((line.split(None, 1)[1].strip() for line in proc.stdout.splitlines()
                         if line.lower().startswith("hostname ") and len(line.split(None, 1)) == 2), None)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.info("presence: ssh -G %s not read: %s", alias, exc)
    _SSH_HOSTS[alias] = host
    return host


def url_host(url: str) -> str | None:
    """The network host a URL reaches; a loopback URL is the tunnel's far end."""
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    if host in ("127.0.0.1", "localhost", "::1"):
        return ssh_hostname(TUNNEL_ALIAS)
    return host


# ============================================================
# Boots, the journal witness, unit results (the harness's seams)
# ============================================================

def boots() -> list[dict]:
    """`[{"boot_id", "first", "last"}]` oldest first, from `journalctl --list-boots`; [] if unread."""
    try:
        proc = subprocess.run(["journalctl", "--list-boots", "-o", "json", "--no-pager"],
                              capture_output=True, text=True, timeout=SUBPROCESS_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("presence: boot list not read: %s", exc)
        return []
    if proc.returncode != 0:
        logger.warning("presence: journalctl --list-boots exit %d", proc.returncode)
        return []
    try:
        rows = json.loads(proc.stdout or "[]")
    except ValueError as exc:
        logger.warning("presence: boot list unparseable: %s", exc)
        return []
    out = []
    for row in sorted((r for r in rows if isinstance(r, dict)), key=lambda r: r.get("index", 0)):
        try:
            out.append({"boot_id": str(row["boot_id"]).replace("-", ""),
                        "first": datetime.fromtimestamp(int(row["first_entry"]) / 1e6, timezone.utc),
                        "last": datetime.fromtimestamp(int(row["last_entry"]) / 1e6, timezone.utc)})
        except (KeyError, TypeError, ValueError) as exc:
            logger.info("presence: boot row skipped (%s: %s)", type(exc).__name__, exc)
            continue
    return out


def _journal_has_entries(start: datetime, end: datetime) -> bool | None:
    """True when the system journal holds an entry inside (start, end), None when unreadable."""
    lo = int(start.timestamp()) + JOURNAL_MARGIN_S
    hi = int(end.timestamp()) - JOURNAL_MARGIN_S
    if hi <= lo:
        return True
    try:
        proc = subprocess.run(["journalctl", "-q", "--no-pager", "-o", "short-unix",
                               "--since", f"@{lo}", "--until", f"@{hi}", "-n", "1"],
                              capture_output=True, text=True, timeout=SUBPROCESS_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("presence: journal witness not read: %s", exc)
        return None
    if proc.returncode != 0:
        return None
    return bool(proc.stdout.strip())


def _unit_result(unit: str) -> tuple[str, datetime | None] | None:
    """`(Result, ExecMainExitTimestamp)` of a user unit, None when unreadable."""
    unit = unit if "." in unit else f"{unit}.service"
    try:
        props = SystemdReader().show(unit, ("Result", "ExecMainExitTimestamp"))
        return props.get("Result", ""), parse_systemd_ts(props.get("ExecMainExitTimestamp"))
    except (SystemdUnreadable, ValueError) as exc:
        logger.warning("presence: %s not read: %s", unit, exc)
        return None


def _send_alert(level: str, summary: str, detail: str, source: str) -> bool:
    from scripts.utils.alert import alert
    return bool(alert(level, summary, detail, source=source).get("telegram"))


def _send_notify(text: str) -> bool:
    from scripts.utils.telegram_notify import notify, own_targets
    return sum(1 for t in sorted(own_targets()) if notify(t, text, source="presence")) > 0


# ============================================================
# Intervals
# ============================================================

@dataclass
class Window:
    kind: str
    start: datetime
    end: datetime
    hosts: list[str] = field(default_factory=list)

    @property
    def minutes(self) -> float:
        return max(0.0, (self.end - self.start).total_seconds() / 60)


def offline_windows(records: list[dict]) -> list[Window]:
    """Runs of laptop-side network failures naming two or more hosts within one cycle.

    A run starts at the earliest record of the first 120-second window holding
    two distinct hosts, continues while the next laptop-side record follows the
    previous one within a cycle, and ends at its last record plus one cycle.
    """
    fails = sorted((r for r in records if r.get("kind") == "net-fail"
                    and r.get("error") in LAPTOP_SIDE_ERRORS and r.get("host")),
                   key=lambda r: r["_t"])
    out: list[Window] = []
    i = 0
    cycle = timedelta(seconds=CYCLE_S)
    while i < len(fails):
        start_t = fails[i]["_t"]
        j = i
        hosts = set()
        while j < len(fails) and fails[j]["_t"] - start_t <= cycle:
            hosts.add(fails[j]["host"])
            j += 1
        if len(hosts) < 2:
            i += 1
            continue
        k = j - 1
        while k + 1 < len(fails) and fails[k + 1]["_t"] - fails[k]["_t"] <= cycle:
            k += 1
            hosts.add(fails[k]["host"])
        out.append(Window("offline", start_t, fails[k]["_t"] + cycle, sorted(hosts)))
        i = k + 1
    return out


def _gap_kind(a: dict, b: dict, *, same_boot: bool) -> str:
    """present, asleep or unknown for the stretch between two passes (or a pass and a boot edge)."""
    wall = max(0.0, (b["_t"] - a["_t"]).total_seconds())
    if wall <= RESUME_GAP_S:
        return "present"
    if same_boot:
        try:
            ran = float(b["boottime"]) - float(a["boottime"])
        except (KeyError, TypeError, ValueError) as exc:
            logger.info("presence: pass without a boot clock, judged by the journal alone (%s)",
                        type(exc).__name__)
            ran = None
        if ran is not None and ran >= wall * VM_RAN_FRACTION:
            return "present"
    witness = _journal_has_entries(a["_t"], b["_t"])
    if witness is None:
        return "unknown"
    return "present" if witness else "asleep"


def _segments(lo: datetime, hi: datetime, records: list[dict]) -> list[Window]:
    """Unclipped present, asleep and off segments, those overlapping [lo, hi] only."""
    boot_list = boots()
    order = {b["boot_id"]: b for b in boot_list}
    segs: list[Window] = []
    for prev, nxt in zip(boot_list, boot_list[1:], strict=False):
        if nxt["first"] > prev["last"] and nxt["first"] >= lo and prev["last"] <= hi:
            segs.append(Window("off", prev["last"], nxt["first"]))
    passes = [r for r in records if r.get("kind") == "pass" and isinstance(r.get("boot_id"), str)]
    first_seen: dict[str, datetime] = {}
    for r in passes:
        first_seen[r["boot_id"]] = min(first_seen.get(r["boot_id"], r["_t"]), r["_t"])

    def key(r):
        b = order.get(r["boot_id"])
        try:
            bt = float(r.get("boottime"))
        except (TypeError, ValueError) as exc:
            logger.info("presence: pass without a boot clock, ordered first in its boot (%s)",
                        type(exc).__name__)
            bt = 0.0
        return (b["first"] if b else first_seen[r["boot_id"]], r["boot_id"], bt)

    passes.sort(key=key)
    for a, b in zip(passes, passes[1:], strict=False):
        if b["_t"] < lo or a["_t"] > hi:
            continue
        if a["boot_id"] == b["boot_id"]:
            if b["_t"] > a["_t"]:
                segs.append(Window(_gap_kind(a, b, same_boot=True), a["_t"], b["_t"]))
            continue
        ba, bb = order.get(a["boot_id"]), order.get(b["boot_id"])
        if ba is None or bb is None:
            if b["_t"] > a["_t"]:
                segs.append(Window("off", a["_t"], b["_t"]))
            continue
        if ba["last"] > a["_t"]:
            edge = {"_t": ba["last"]}
            segs.append(Window(_gap_kind(a, edge, same_boot=False), a["_t"], ba["last"]))
        if b["_t"] > bb["first"]:
            segs.append(Window("present", bb["first"], b["_t"]))
    if passes:
        last = passes[-1]["_t"]
        segs.append(Window("present", last, last + timedelta(seconds=CYCLE_S)))
    return segs


def _overlay(base: list[Window], top: list[Window], over: tuple[str, ...]) -> list[Window]:
    """`base` with each `top` window replacing the parts whose kind is in `over`."""
    out = list(base)
    for w in top:
        nxt = []
        for s in out:
            if s.kind not in over or s.end <= w.start or s.start >= w.end:
                nxt.append(s)
                continue
            if s.start < w.start:
                nxt.append(Window(s.kind, s.start, w.start))
            nxt.append(Window(w.kind, max(s.start, w.start), min(s.end, w.end), list(w.hosts)))
            if s.end > w.end:
                nxt.append(Window(s.kind, w.end, s.end))
        out = nxt
    return out


def intervals(start: datetime, end: datetime, records: list[dict] | None = None) -> list[Window]:
    """Ordered windows covering [start, end] exactly, kinds from `KINDS`."""
    start, end = _aware(start), _aware(end)
    if end <= start:
        return []
    records = read_records() if records is None else records
    segs = sorted(_segments(start, end, records), key=lambda w: w.start)
    timeline: list[Window] = []
    cursor = start
    for s in segs:
        a, b = max(s.start, cursor), min(s.end, end)
        if b <= a:
            continue
        if a > cursor:
            timeline.append(Window("unknown", cursor, a))
        timeline.append(Window(s.kind, a, b))
        cursor = b
        if cursor >= end:
            break
    if cursor < end:
        timeline.append(Window("unknown", cursor, end))
    offline = [Window(w.kind, max(w.start, start), min(w.end, end), w.hosts)
               for w in offline_windows(records) if w.end > start and w.start < end]
    timeline = _overlay(timeline, offline, over=("present", "unknown"))
    merged: list[Window] = []
    for w in timeline:
        if merged and merged[-1].kind == w.kind and merged[-1].end == w.start:
            merged[-1].end = w.end
            merged[-1].hosts = sorted(set(merged[-1].hosts) | set(w.hosts))
        elif w.end > w.start:
            merged.append(w)
    return merged


def classify(start: datetime, end: datetime, records: list[dict] | None = None) -> dict[str, float]:
    """Minutes per kind over [start, end], every kind present."""
    out = dict.fromkeys(KINDS, 0.0)
    for w in intervals(start, end, records):
        out[w.kind] += w.minutes
    return {k: round(v, 1) for k, v in out.items()}


def absent_minutes(start: datetime, end: datetime, records: list[dict] | None = None) -> int:
    """Whole minutes the laptop was asleep, off or offline over [start, end]."""
    minutes = classify(start, end, records)
    return int(sum(minutes[k] for k in ABSENT_KINDS))


def absence_windows(lo: datetime, hi: datetime, records: list[dict] | None = None) -> list[Window]:
    """Asleep, off and offline windows overlapping [lo, hi], with their true edges.

    Only a window that begins at or after `lo - GATE_LOOKBACK` keeps its true
    start; `intervals` is asked for that wider range so a long absence is not cut.
    An offline window that `intervals` cut at `hi` gets back its true end (its
    last failure plus one cycle), which may lie after `hi`: such a window has
    not ended at `hi`, and a caller tells so by `end > hi`.
    """
    records = read_records() if records is None else records
    wide_lo = lo - GATE_LOOKBACK
    true_offline = offline_windows(records)
    out = []
    for w in intervals(wide_lo, hi, records):
        if w.kind not in ABSENT_KINDS or w.end <= lo or w.start >= hi:
            continue
        if w.kind == "offline" and w.end >= hi:
            ends = [o.end for o in true_offline if o.start < w.end <= o.end]
            if ends and max(ends) > w.end:
                w = Window(w.kind, w.start, max(ends), list(w.hosts))
        out.append(w)
    return out


def absence_at(t: datetime, records: list[dict] | None = None) -> Window | None:
    """The absence whose span or 30-minute grace after it holds `t`, None when there is none."""
    t = _aware(t)
    grace = timedelta(seconds=RESUME_GRACE_S)
    for w in reversed(absence_windows(t - grace, t, records)):
        if w.start <= t < w.end + grace:
            return w
    return None


def offline_hosts(now: datetime, records: list[dict] | None = None) -> tuple[Window | None, set[str]]:
    """The offline window still open at `now` (its end not passed), and its hosts."""
    records = read_records() if records is None else records
    live = [w for w in offline_windows(records) if w.start <= now <= w.end]
    if not live:
        return None, set()
    w = live[-1]
    return w, set(w.hosts)


# ============================================================
# The gate
# ============================================================

@dataclass
class Decision:
    outcome: str                 # send | send-labelled | hold | suppress
    label: str = ""
    until: datetime | None = None
    record: dict | None = None


def _absence_label(w: Window, now: datetime) -> str:
    back = max(0, int((now - w.end).total_seconds() // 60))
    return (f"laptop {w.kind} {_hhmm(w.start)} to {_hhmm(w.end)} {_zone_label()}; "
            f"still failing {back} min after it came back")


def _open_label(w: Window) -> str:
    return f"laptop {w.kind} since {_hhmm(w.start)} {_zone_label()}, not back yet"


def _unknown_label(age: float | None) -> str:
    if age is None:
        return "laptop presence unknown: the watchdog has recorded no pass"
    return f"laptop presence unknown: the watchdog's last pass was {int(age // 60)} min ago"


def _held_path() -> Path:
    return _state_dir(create=True) / HELD_NAME


def _key(name: str, failed_since: datetime) -> str:
    return f"{name}|{_iso(failed_since)}"


def decide(failed_since: datetime, now: datetime,
           records: list[dict] | None = None) -> tuple[Decision, Window | None]:
    """Hold, send-labelled or send for a listed resource, and the absence window behind it.

    Pure over the record (and the boot list and journal witness it reads);
    writes nothing. `gate` adds the suppress check and the record.
    """
    failed_since, now = _aware(failed_since), _aware(now)
    records = read_records() if records is None else records
    age = last_pass_age(now, records)
    stale = age is None or age >= WATCHDOG_STALE_S
    grace = timedelta(seconds=RESUME_GRACE_S)
    # From one grace before the failure: an absence that ended before the failure
    # began still covers it while its grace runs (D3, R1). Only an absence that
    # has ended starts a grace; one still open (an offline run whose true end is
    # after `now`) labels the failure instead, since the laptop is not back.
    found = absence_windows(failed_since - grace, now, records)
    still_open = next((w for w in reversed(found) if w.start <= now < w.end), None)
    if still_open is not None:
        return Decision("send-labelled", label=_open_label(still_open)), still_open
    windows = [w for w in found if w.end <= now]
    latest = windows[-1] if windows else None
    covering = next((w for w in reversed(windows) if w.start <= failed_since < w.end + grace), None)
    if not stale and latest is not None and now < latest.end + grace and failed_since >= latest.start:
        return Decision("hold", until=latest.end + grace), latest
    if covering is not None:
        return Decision("send-labelled", label=_absence_label(covering, now)), covering
    if stale:
        return Decision("send-labelled", label=_unknown_label(age)), None
    return Decision("send"), None


def _reported(held: dict, key: str) -> dict | None:
    """The held or sent record of one failure, which makes `gate` return `suppress`."""
    rec = held.get(key)
    return rec if isinstance(rec, dict) and rec.get("state") in ("held", "sent") else None


def preview(resource: str, failed_since: datetime, now: datetime) -> tuple[Decision, Window | None]:
    """What `gate` would return now, the suppress check included; writes nothing.

    For a dry run and the `gate-check` command. Reads `held-alerts.json` without
    creating the state directory or taking the lock.
    """
    name = resource_name(resource)
    if not is_external(name):
        return Decision("send"), None
    failed_since, now = _aware(failed_since), _aware(now)
    held = _load_json(_state_dir(create=False) / HELD_NAME) or {}
    existing = _reported(held, _key(name, failed_since))
    if existing is not None:
        return Decision("suppress", record=existing), None
    return decide(failed_since, now)


def gate(resource: str, failed_since: datetime, now: datetime, *, level: str = "critical",
         summary: str = "", detail: str = "", source: str = "", channel: str = "alert",
         heading: str = "") -> Decision:
    """Decide whether a failure of `resource` may be reported now (see the module docstring).

    `summary`, `detail`, `source`, `channel` (`alert` or `notify`) and `heading`
    (the exact text a `notify` message starts with) are stored with a held
    record so `release_due` can send it the way the caller would have.
    """
    name = resource_name(resource)
    if not is_external(name):
        return Decision("send")
    failed_since, now = _aware(failed_since), _aware(now)
    path = _held_path()
    with file_lock(path.with_name(path.name + ".lock"), label="presence") as locked:
        if not locked:
            # Writing unlocked could drop another record (HOS-478 review); send,
            # the loud direction, and record nothing.
            logger.warning("presence: %s lock not held; %s sent without a record", path.name, name)
            return Decision("send")
        held = _load_json(path)
        key = _key(name, failed_since)
        if held is None:
            # HOS-573: a damaged file is moved aside whole, never written over;
            # writing it back erased every other held alert. This alert goes out
            # now, the loud direction, and is recorded as sent in a fresh file.
            try:
                wreck = quarantine_file(path)
            except OSError as exc:
                logger.warning("presence: %s is damaged and could not be moved aside (%s); "
                               "%s sent without a record", path.name, exc, name)
                return Decision("send")
            logger.warning("presence: %s was damaged; moved to %s, started fresh, %s sent now",
                           path.name, quarantine_ref(wreck), name)
            rec = {"resource": name, "failed_since": _iso(failed_since), "level": level,
                   "summary": summary, "detail": detail, "source": source, "channel": channel,
                   "heading": heading, "label": "", "window": None, "state": "sent",
                   "held_at": None, "deadline": None, "closed_at": _iso(now)}
            _write_json_atomic(path, {key: rec})
            return Decision("send", record=rec)
        existing = _reported(held, key)
        if existing is not None:
            # `seen_at` keeps the unit-failure alert's marker current on a
            # script's later runs of the same failure (see `script_alerted`).
            existing["seen_at"] = _iso(now)
            _write_json_atomic(path, held)
            return Decision("suppress", record=existing)
        decision, window = decide(failed_since, now)
        rec = {"resource": name, "failed_since": _iso(failed_since), "level": level,
               "summary": summary, "detail": detail, "source": source, "channel": channel,
               "heading": heading, "label": decision.label,
               "window": ({"kind": window.kind, "start": _iso(window.start), "end": _iso(window.end)}
                          if window else None)}
        if decision.outcome == "hold":
            rec.update(state="held", held_at=_iso(now), deadline=_iso(decision.until),
                       closed_at=None)
        else:
            rec.update(state="sent", held_at=None, deadline=None, closed_at=_iso(now))
        held[key] = rec
        _write_json_atomic(path, held)
        decision.record = rec
        return decision


def script_alerted(unit: str, exit_ts: datetime | None) -> dict | None:
    """A held or sent record of the unit's own script within `UNIT_MARKER_S` of its exit.

    The unit-failure alert skips such a unit: its own script already reported
    this failure, or holds it. Records the unit-failure alert wrote are not
    markers. None when there is none, or no exit time to compare against.
    """
    if exit_ts is None:
        return None
    name = resource_name(unit)
    held = _load_json(_state_dir(create=False) / HELD_NAME) or {}
    best = None
    for rec in held.values():
        if not isinstance(rec, dict) or rec.get("state") not in ("held", "sent"):
            continue
        if rec.get("source") == "unit-failure-alert":
            continue
        res = str(rec.get("resource", ""))
        if name not in (res, res.split(":", 1)[0]):
            continue
        for stamp in (rec.get("held_at"), rec.get("closed_at"), rec.get("seen_at")):
            t = parse_iso(stamp)
            if t is not None and abs((t - exit_ts).total_seconds()) <= UNIT_MARKER_S:
                best = rec
    return best


# ============================================================
# The failure clock
# ============================================================

def _failing_path() -> Path:
    return _state_dir(create=True) / FAILING_NAME


def mark_failing(resource: str, now: datetime) -> datetime:
    """The first-failure time of `resource`, stored on the first call and kept after."""
    name = resource_name(resource)
    path = _failing_path()
    with file_lock(path.with_name(path.name + ".lock"), label="presence") as locked:
        data = _load_json(path)
        if data is None:
            if not locked:
                # Never moved or written unlocked; the next call repairs it.
                logger.warning("presence: %s is damaged and its lock is not held; %s not stored",
                               path.name, name)
                return _aware(now)
            # HOS-573: a damaged file is moved aside whole, never written over;
            # writing it back erased every other resource's clock.
            try:
                wreck = quarantine_file(path)
            except OSError as exc:
                logger.warning("presence: %s is damaged and could not be moved aside (%s); "
                               "%s not stored", path.name, exc, name)
                return _aware(now)
            logger.warning("presence: %s was damaged; moved to %s, clocks started fresh",
                           path.name, quarantine_ref(wreck))
            data = {}
        since = parse_iso(data.get(name))
        if since is None:
            since = _aware(now)
            if not locked:
                # HOS-478 review: never write unlocked; the next call stores it.
                logger.warning("presence: %s lock not held; %s not stored", path.name, name)
                return since
            data[name] = _iso(since)
            _write_json_atomic(path, data)
        return since


def mark_ok(resource: str, now: datetime | None = None) -> None:
    """Clear the failure clock of `resource`; nothing to do when it is not failing."""
    name = resource_name(resource)
    path = _failing_path()
    with file_lock(path.with_name(path.name + ".lock"), label="presence") as locked:
        if not locked:
            # HOS-478 review: never write unlocked; the next successful run clears it.
            logger.warning("presence: %s lock not held; %s not cleared", path.name, name)
            return
        data = _load_json(path)
        if not data or name not in data:
            return
        del data[name]
        _write_json_atomic(path, data)


def _still_failing(rec: dict) -> bool:
    """Design Decision 4: is a held failure still there at its deadline? Unreadable counts as failing."""
    if rec.get("source") == "unit-failure-alert":
        result = _unit_result(rec["resource"])
        if result is None:
            return True
        res, exit_ts = result
        back = parse_iso((rec.get("window") or {}).get("end"))
        # Resolved only by a successful run that finished after the laptop came back.
        return not (res == "success" and exit_ts is not None and back is not None and exit_ts > back)
    data = _load_json(_state_dir(create=False) / FAILING_NAME)
    if data is None:
        return True
    return data.get(rec.get("resource")) == rec.get("failed_since")


def _message(rec: dict, label: str) -> tuple[str, str]:
    summary = f"{rec.get('summary') or rec.get('resource')} ({label})" if label else str(rec.get("summary"))
    return summary, str(rec.get("detail") or "")


def release_due(now: datetime | None = None) -> list[tuple[str, str]]:
    """Send every held record past its deadline that is still failing; mark the resolved ones.

    Returns `[(key, "sent" | "resolved" | "not-delivered")]`. A record whose
    send was not delivered stays held, and the next call tries again. Each
    record's new state is written the moment it changes, so a send or a check
    that raises on a later record never leaves a delivered one marked held.
    """
    now = _aware(now or _now())
    path = _held_path()
    done: list[tuple[str, str]] = []
    with file_lock(path.with_name(path.name + ".lock"), label="presence") as locked:
        if not locked:
            # HOS-478 review: never write unlocked; the next watchdog pass releases them.
            logger.warning("presence: %s lock not held; held alerts not released this pass", path.name)
            return done
        held = _load_json(path)
        if not held:
            return done
        for key, rec in sorted(held.items()):
            if not isinstance(rec, dict) or rec.get("state") != "held":
                continue
            deadline = parse_iso(rec.get("deadline"))
            if deadline is not None and deadline > now:
                continue
            if not _still_failing(rec):
                rec.update(state="resolved", closed_at=_iso(now))
                _write_json_atomic(path, held)
                logger.info("presence: %s resolved within its grace; not sent", key)
                done.append((key, "resolved"))
                continue
            w = rec.get("window") or {}
            ws, we = parse_iso(w.get("start")), parse_iso(w.get("end"))
            label = (_absence_label(Window(str(w.get("kind")), ws, we), now)
                     if ws is not None and we is not None else _unknown_label(None))
            summary, detail = _message(rec, label)
            if rec.get("channel") == "notify":
                text = f"{rec.get('heading') or ''}{summary}" + (f"\n\n{detail}" if detail else "")
                delivered = _send_notify(text)
            else:
                delivered = _send_alert(str(rec.get("level") or "critical"), summary, detail,
                                        str(rec.get("source") or "presence"))
            if not delivered:
                logger.warning("presence: %s due but not delivered; the next release retries", key)
                done.append((key, "not-delivered"))
                continue
            rec.update(state="sent", closed_at=_iso(now), label=label, released=True)
            _write_json_atomic(path, held)
            done.append((key, "sent"))
    return done
