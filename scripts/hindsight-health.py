#!/usr/bin/env python3
"""Hourly health check of a remote Hindsight deployment, run from the operator's laptop.

    hindsight-health.py check       # evaluate, notify on a change of state, exit 1 if unhealthy
    hindsight-health.py show        # evaluate and print, never notify
    hindsight-health.py self-test   # the problem rules on fixed snapshots, no network

The server holds no credential for any notification channel. This laptop asks it
for a read-only snapshot through a dedicated ssh user whose forced command prints
JSON (`scripts/server/hindsight-status.py`), checks what only the laptop can see
(the tunnel, the web UI through it, the age of the newest verified backup copy
here), and tells the operator through his own sink. So a message can reach no one
but him.

Problems raised: tunnel down or API not ready; web UI not answering over TLS; newest
verified local backup older than `HINDSIGHT_HEALTH_BACKUP_MAX_H` (default 26); server
unreachable; any watched service not active; cliproxy-update HALT; an expired
subscription login of the proxy (cliproxy-update AUTH_EXPIRED, with the login command,
for as long as the file exists); any proxy update, rollback, refusal, deferral or
expired-login event since the previous run; certificate on the server with fewer
than 20 days left (the renewal did not arrive); root disk above 75 %;
Hindsight operations waiting while none has completed for 30 minutes; LLM 401/403
in the last hour (the first sign of an account problem); any Hindsight async
operation in status failed, as one line with the total and, per operation type, the
count and the newest failure's time (read only: nothing here retries, cancels or
deletes an operation); a mental model whose automatic refresh Hindsight paused after a failure, for as long as it stays paused; server backup status not ok; the server's weekly backup verify failed; any field the server could not read.

A message goes out only when the set of problems CHANGES, including the all-clear,
so an offline laptop or a known fault does not repeat every hour. Proxy events are
reported once each.

Extraction failures (HOS-400): Hindsight's retain, reflect and consolidation roles call the
proxy alias gpt-6-hs-extract, served by gpt-6.1-sol and, when that fails, gpt-6-luna.
Only requests left without an answer are reported (HOS-417): the snapshot's
`extraction_unrecovered` counts the requests gpt-6.1-sol failed that did not end with status
200, or whose result could not be matched, since the previous run (see extraction_notice).
A failover that ended 200 sends nothing. One line in the same message when such requests
appear after a window with none, and one when a window with none follows one with them. No
line claims which model answered, because nothing on the server records it. The state file
keeps only whether the last window had such requests, under
`extraction_unrecovered_failing`; keys it no longer uses (an older `extraction_failing` or
`extraction_route`) are ignored. Settings from the gitignored `.env`: `HINDSIGHT_HEALTH_HOST`
(ssh alias of the monitor user), `HINDSIGHT_HEALTH_UI_NAME` (the FQDN served
through the tunnel), `HINDSIGHT_HEALTH_API_URL` (default http://127.0.0.1:8888),
`HINDSIGHT_BACKUP_DIR` (shared with backup-pull.py).

Laptop presence (HOS-475): the three problems only the laptop's view raises (the
tunnel, the web UI, the ssh snapshot) pass the presence gate of
`scripts/utils/presence.py`. Inside the 30-minute grace after a sleep, shutdown or
network loss such a problem is held: it is left out of the message and of the saved
problem set, and the gate's release sends it later, labelled, if it is still failing.
One that began during such an absence carries the label. The server's own rules pass
ungated. Network errors these three saw are recorded with the host reached, and the
backup age line says how many minutes of it the laptop was absent.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.utils.api import load_api_key  # noqa: E402
from scripts.utils import presence  # noqa: E402
from scripts.utils.telegram_notify import notify, own_targets  # noqa: E402

STATE = Path.home() / ".local" / "state" / "hindsight-health.json"
SSH_TIMEOUT_S = 60
# The memory server's firewall limits ssh connections per 30 seconds per address, so one refused connection is retried once after the window (HOS-460).
SSH_RETRY_AFTER_S = 35
EXTRACT_PRIMARY = "gpt-6.1-sol"
HEADING = "HEADING OS memory server:\n- "
# The problems only the laptop's view raises, by the text they start with, and the
# presence resource each is gated as (HOS-475). The server's rules are not here.
LAPTOP_PROBLEMS = (
    ("tunnel down or API not ready", "hindsight-health:tunnel"),
    ("Hindsight API not ready", "hindsight-health:tunnel"),
    ("web UI", "hindsight-health:webui"),
    ("server unreachable for the health check", "hindsight-health:snapshot"),
)


def _laptop_key(problem: str) -> str | None:
    return next((key for prefix, key in LAPTOP_PROBLEMS if problem.startswith(prefix)), None)


def _note_network(host: str | None, err, *, ssh: bool = False) -> None:
    """Record a network error one of the laptop-side checks saw (HOS-475)."""
    kind = presence.classify_error(err)
    if kind is None and (isinstance(err, subprocess.TimeoutExpired) or (ssh and "exit 255" in str(err))):
        kind = "timeout"  # no telling class; a timeout never counts as offline
    if kind is None or not host:
        return
    try:
        presence.note_network_failure("hindsight-health", host, kind)
    except Exception as exc:  # noqa: BLE001 - the presence record must not stop the check
        print(f"hindsight-health: network failure not recorded: {type(exc).__name__}: {exc}",
              file=sys.stderr)


def _setting(name: str, default: str | None = None) -> str:
    value = load_api_key(name, required=False) or default
    if not value:
        raise ValueError(f"{name} is not set in .env")
    return value


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _load_status_module():
    """The server's own status script holds the judging rules; load it by path (its
    file name has a dash) so the laptop and the server's pulse can never disagree."""
    path = Path(__file__).resolve().parent / "server" / "hindsight-status.py"
    spec = importlib.util.spec_from_file_location("hindsight_status", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


server_problems = _load_status_module().problems


def _snapshot(host: str, since: str, until: str) -> dict:
    """Read the server's status snapshot over ssh, retrying once after exit 255 (HOS-460)."""
    cmd = ["ssh", host, "--", "--since", since, "--until", until]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=SSH_TIMEOUT_S, check=False)
    if proc.returncode == 255:
        time.sleep(SSH_RETRY_AFTER_S)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=SSH_TIMEOUT_S, check=False)
    if proc.returncode != 0:
        raise OSError(f"ssh {host} exit {proc.returncode}: {proc.stderr.strip()[-300:]}")
    return json.loads(proc.stdout)


def _ui_ok(name: str) -> str | None:
    """None when the UI answers over TLS through the tunnel on 127.0.0.1:443."""
    ctx = ssl.create_default_context()
    try:
        with socket.create_connection(("127.0.0.1", 443), timeout=10) as raw, \
                ctx.wrap_socket(raw, server_hostname=name) as tls:
            tls.sendall(f"HEAD / HTTP/1.1\r\nHost: {name}\r\nConnection: close\r\n\r\n".encode())
            status = tls.recv(64).decode("latin-1").split(" ")
        code = int(status[1]) if len(status) > 1 and status[1].isdigit() else 0
        return None if code in (200, 307, 308) else f"web UI answered {code}"
    except (OSError, ssl.SSLError) as exc:
        return f"web UI not reachable over TLS: {exc}"


def _utc(stamp: str) -> str:
    """A window boundary or failure time for a notice line, to the second: a coarser time
    could name a moment before a failure it claims came after."""
    return datetime.fromisoformat(stamp).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def unrecovered_from(snap: dict) -> dict | None:
    """{"count", "first", "last", "recovered"} of the unrecovered extraction requests in a
    snapshot (pure), or None when the snapshot does not carry the count (an older status
    script) or carries null (the journal could not be read): unknown, never zero."""
    if snap.get("extraction_unrecovered") is None:
        return None
    return {"count": snap["extraction_unrecovered"], "first": snap.get("extraction_unrecovered_first"),
            "last": snap.get("extraction_unrecovered_last"), "recovered": snap.get("extraction_recovered")}


def extraction_notice(failing_before: bool | None, unrecovered: dict | None,
                      since: str) -> tuple[bool | None, str | None]:
    """(failing now, notice line or None) for one window (pure). `unrecovered` is
    unrecovered_from(snapshot), None when unknown, which leaves the state as it was and
    says nothing. `since` is where the window starts. A line when unrecovered requests
    appear after a window with none (a first run with them included), and when a window
    with none follows one with them; a first run with none is silent, and so is a window
    whose failures all recovered. Every line states only what the journal lines show."""
    if unrecovered is None or unrecovered.get("count") is None:
        return failing_before, None
    count = unrecovered["count"]
    if count > 0:
        if failing_before:
            return True, None
        noun = "request" if count == 1 else "requests"
        return True, (f"- {count} extraction {noun} failed without an answer between "
                      f"{_utc(unrecovered['first'])} and {_utc(unrecovered['last'])} "
                      f"({EXTRACT_PRIMARY} failed and the request did not end with status 200, "
                      f"or its result could not be matched)")
    if failing_before:
        return False, f"- no extraction request failed without an answer since {_utc(since)}"
    return False, None


def evaluate(now: datetime, state: dict, *, record: bool = False
             ) -> tuple[list[str], list[dict], dict | None, bool]:
    """(problems, proxy events, unrecovered extraction requests, snapshot read). The third
    is None when the server's snapshot does not carry it (an older status script, or a
    read that failed, which then raises its own problem). The last is False when the
    snapshot could not be read at all, so the caller keeps the window open. `record`
    writes the network errors seen into the presence record (HOS-475)."""
    problems: list[str] = []
    api = _setting("HINDSIGHT_HEALTH_API_URL", "http://127.0.0.1:8888")
    if not api.startswith(("http://", "https://")):
        raise ValueError(f"HINDSIGHT_HEALTH_API_URL must be http(s): {api}")
    try:
        with urllib.request.urlopen(f"{api}/health/ready", timeout=10) as r:  # noqa: S310 - scheme checked above
            if r.status != 200:
                problems.append(f"Hindsight API not ready ({r.status})")
    except (urllib.error.URLError, OSError) as exc:
        problems.append(f"tunnel down or API not ready: {exc}")
        if record and not isinstance(exc, urllib.error.HTTPError):
            _note_network(presence.url_host(api), exc)
    ui = _ui_ok(_setting("HINDSIGHT_HEALTH_UI_NAME"))
    if ui:
        problems.append(ui)
        if record and ui.startswith("web UI not reachable"):
            _note_network(presence.url_host("https://127.0.0.1"), ui)
    root = Path(_setting("HINDSIGHT_BACKUP_DIR")).expanduser()
    max_h = float(_setting("HINDSIGHT_HEALTH_BACKUP_MAX_H", "26"))
    last = root / "LAST_VERIFIED"
    if not last.exists():
        problems.append("no verified backup copy on this laptop")
    else:
        taken = datetime.strptime(last.read_text(encoding="utf-8").strip(), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        age_h = (now - taken).total_seconds() / 3600
        if age_h > max_h:
            try:
                absent = presence.absent_minutes(taken, now)
            except Exception as exc:  # noqa: BLE001 - the age line stands without the note
                print(f"hindsight-health: presence not read: {type(exc).__name__}: {exc}", file=sys.stderr)
                absent = 0
            note = f" (laptop absent {absent} min of it)" if absent > 0 else ""
            problems.append(f"newest verified backup copy here is {age_h:.0f} h old{note}")
    events: list[dict] = []
    failures: dict | None = None
    read = False
    try:
        # The window ends at `now`, the instant cmd_check saves as the next window's start,
        # so a line logged while the read runs falls in exactly one window (HOS-417 review r1).
        snap = _snapshot(_setting("HINDSIGHT_HEALTH_HOST"), state.get("last_run", "1970-01-01T00:00:00+00:00"),
                         now.isoformat(timespec="seconds"))
        read = True
        problems += server_problems(snap, now)
        events = snap.get("proxy_events", [])
        failures = unrecovered_from(snap)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        problems.append(f"server unreachable for the health check: {exc}")
        if record and not isinstance(exc, json.JSONDecodeError):
            _note_network(presence.ssh_hostname(_setting("HINDSIGHT_HEALTH_HOST")), exc, ssh=True)
    return problems, events, failures, read


def _send(text: str) -> None:
    delivered = sum(1 for t in sorted(own_targets()) if notify(t, text))
    if not delivered:
        print("hindsight-health: NO NOTIFICATION SENT, no operator sink is configured or the"
              " transport refused.", file=sys.stderr)


def _gate_laptop_problems(problems: list[str], now: datetime) -> tuple[set[str], set[str], dict[str, str]]:
    """(held, already sent, labels) for the laptop-side problems, through the presence gate.

    "Already sent" is a problem whose failure the gate suppresses because it was
    sent before, by this check or by the gate's release: one failure, one
    message, whatever its wording says this run.

    Every laptop-side check with no problem this run has its failure clock cleared, so
    a held one resolves rather than being sent. A gate that cannot run leaves the
    problem to be reported as before.
    """
    held: set[str] = set()
    already: set[str] = set()
    labels: dict[str, str] = {}
    seen: set[str] = set()
    for p in problems:
        key = _laptop_key(p)
        if key is None or key in seen:
            continue
        seen.add(key)
        try:
            since = presence.mark_failing(key, now)
            g = presence.gate(key, since, now, level="critical", summary=p, detail="",
                              source="hindsight-health", channel="notify", heading=HEADING)
        except Exception as exc:  # noqa: BLE001 - presence unreadable: report as before
            print(f"hindsight-health: presence gate failed for {key}: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            continue
        rec = g.record or {}
        if g.outcome == "hold" or (g.outcome == "suppress" and rec.get("state") == "held"):
            held.add(p)
        elif g.outcome == "suppress":
            already.add(p)
        elif g.label:
            labels[p] = g.label
    for key in {k for _, k in LAPTOP_PROBLEMS} - seen:
        try:
            presence.mark_ok(key, now)
        except Exception as exc:  # noqa: BLE001 - a stale clock only labels a later alert
            print(f"hindsight-health: presence clock of {key} not cleared: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
    return held, already, labels


def cmd_check(args) -> int:
    now = _now()
    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    since = state.get("last_run", "1970-01-01T00:00:00+00:00")
    problems, events, failures, read = evaluate(now, state, record=not args.dry)
    failing, notice = extraction_notice(state.get("extraction_unrecovered_failing"), failures, since)
    for p in problems:
        print(f"PROBLEM {p}")
    for ev in events:
        print(f"EVENT {json.dumps(ev, ensure_ascii=False)}")
    print(f"EXTRACTION failing={'unknown' if failing is None else failing} {failures}"
          + (f" {notice}" if notice else ""))
    if not args.dry:
        held, already, labels = _gate_laptop_problems(problems, now)
        reported = [p for p in problems if p not in held]
        before = set(state.get("problems", []))
        lines = []
        if set(reported) != before:
            # A laptop-side failure already sent is never listed again, even when
            # its wording changed or another problem changed the set.
            lines += ([f"- {p}" + (f" ({labels[p]})" if p in labels else "")
                       for p in reported if p not in already]
                      if reported else ["all clear again"])
        lines += [f"- proxy {ev.get('event')}: {ev.get('tag', '')} {ev.get('reason', '')}".rstrip() for ev in events]
        if notice:
            lines.append(notice)
        if lines:
            _send("HEADING OS memory server:\n" + "\n".join(lines))
        STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE.with_name(STATE.name + ".tmp")
        # An unread snapshot keeps the previous window start, so what happened on the server
        # meanwhile is reported by the next run that reaches it (HOS-417).
        # A held problem stays out of the saved set, so the next run still sees it as new.
        new_state = {"problems": reported, "extraction_unrecovered_failing": failing}
        last_run = now.isoformat(timespec="seconds") if read else state.get("last_run")
        if last_run is not None:
            new_state["last_run"] = last_run
        tmp.write_text(json.dumps(new_state), encoding="utf-8")
        os.replace(tmp, STATE)
    if not problems:
        print("healthy")
    return 1 if problems else 0


def cmd_self_test(_args) -> int:
    now = datetime(2026, 10, 1, tzinfo=timezone.utc)
    good = {"services": {"a": "active"}, "halt": None, "cert_not_after": "2026-12-28T14:06:55+00:00",
            "disk_pct": 4.0, "queue_waiting": 0, "queue_oldest_min": 0.0, "queue_last_done_min": 3.0,
            "llm_auth_errors": 0, "backup_status": "ok", "verify_result": "success", "errors": []}
    since = "2026-11-20T19:00:00+04:00"
    f0 = {"count": 0, "first": None, "last": None}
    f3 = {"count": 3, "first": "2026-11-20T15:01:10+00:00", "last": "2026-11-20T15:20:59+00:00"}
    recovered_only = unrecovered_from({"extraction_unrecovered": 0, "extraction_unrecovered_first": None,
                                       "extraction_unrecovered_last": None, "extraction_recovered": 4})
    one = unrecovered_from({"extraction_unrecovered": 1, "extraction_unrecovered_first": "2026-11-20T15:01:10+00:00",
                            "extraction_unrecovered_last": "2026-11-20T15:01:10+00:00", "extraction_recovered": 2})
    cases = [
        ("healthy snapshot raises nothing", server_problems(good, now) == []),
        ("inactive service raised", len(server_problems({**good, "services": {"a": "failed"}}, now)) == 1),
        ("HALT raised", len(server_problems({**good, "halt": "rollback failed"}, now)) == 1),
        ("expired proxy login raised", server_problems({**good, "auth_expired": "claude 2026-10-30T02:00:00+00:00 x"}, now)
         == ["CLIProxyAPI on the memory server: the claude login expired; log in again "
             "(cli-proxy-api -claude-login -no-browser as user cliproxyapi, callback tunnel on port 54545)"]),
        ("no expired proxy login raises nothing", server_problems({**good, "auth_expired": None}, now) == []),
        ("cert under 20 days raised", len(server_problems({**good, "cert_not_after": "2026-10-15T00:00:00+00:00"}, now)) == 1),
        ("disk over 75 % raised", len(server_problems({**good, "disk_pct": 80.0}, now)) == 1),
        ("stalled queue raised", len(server_problems({**good, "queue_waiting": 5, "queue_oldest_min": 50.0,
                                                      "queue_last_done_min": 45.0}, now)) == 1),
        ("long moving queue raises nothing", server_problems({**good, "queue_waiting": 106, "queue_oldest_min": 300.0,
                                                              "queue_last_done_min": 0.0}, now) == []),
        ("failed weekly verify raised", len(server_problems({**good, "verify_result": "exit-code"}, now)) == 1),
        ("LLM 401/403 raised", len(server_problems({**good, "llm_auth_errors": 2}, now)) == 1),
        ("unreadable field raised", len(server_problems({**good, "errors": ["cert: x"]}, now)) == 1),
        ("backup status not ok raised", len(server_problems({**good, "backup_status": "error"}, now)) == 1),
        ("paused mental model raised", len(server_problems({**good, "mm_paused": [
            {"bank": "main", "id": "a1", "name": "Alpha notes", "failed_at": "2026-09-30T20:00:00+00:00",
             "last_refreshed_at": None}]}, now)) == 1),
        ("unrecovered requests after a quiet window noticed with the count and both times",
         extraction_notice(False, f3, since)
         == (True, "- 3 extraction requests failed without an answer between 2026-11-20 15:01:10 UTC and "
                   "2026-11-20 15:20:59 UTC (gpt-6.1-sol failed and the request did not end with status 200, "
                   "or its result could not be matched)")),
        ("one unrecovered request uses the singular",
         extraction_notice(False, one, since)[1].startswith("- 1 extraction request failed without an answer between")),
        ("a window whose failures all recovered sends nothing",
         extraction_notice(False, recovered_only, since) == (False, None)),
        ("a clean window after unrecovered requests sends the all-clear with the window start",
         extraction_notice(True, recovered_only, since)
         == (False, "- no extraction request failed without an answer since 2026-11-20 15:00:00 UTC")),
        ("unrecovered again after unrecovered is silent", extraction_notice(True, f3, since) == (True, None)),
        ("a snapshot without the key is unknown", unrecovered_from({"extraction_failures": 3}) is None),
        ("a snapshot with a null count is unknown", unrecovered_from({"extraction_unrecovered": None}) is None),
        ("an unknown snapshot leaves the state and says nothing",
         extraction_notice(True, unrecovered_from({}), since) == (True, None)),
        ("a quiet window after a quiet one is silent", extraction_notice(False, f0, since) == (False, None)),
        ("first run with no state and no failures is silent", extraction_notice(None, f0, since) == (False, None)),
        ("first run with no state and failures is noticed", extraction_notice(None, f3, since)[1] is not None),
        ("an unreadable count leaves the state and says nothing", extraction_notice(True, None, since) == (True, None)),
        ("a count of None leaves the state", extraction_notice(False, {"count": None}, since) == (False, None)),
    ]
    failures = 0
    for label, ok in cases:
        failures += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {label}")
    print(f"{len(cases) - failures}/{len(cases)} passed")
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check").set_defaults(fn=cmd_check, dry=False)
    sub.add_parser("show").set_defaults(fn=cmd_check, dry=True)
    sub.add_parser("self-test").set_defaults(fn=cmd_self_test)
    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except ValueError as exc:
        print(f"hindsight-health: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
