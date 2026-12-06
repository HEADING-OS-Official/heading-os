#!/usr/bin/env python3
"""inference-queue.py - the local model queue in front of Lemonade (HOS-438).

Loads a model when its requests are due and serves them in deadline order. A
model stays loaded after its rows; loading another model first unloads it; the
idle sweep unloads any loaded model, pinned or not, idle for five minutes.
Models named in keep_loaded in config/inference-hosts.yaml are exempt from both
rules (HOS-459, HOS-469).
The rules and the server contract are in scripts/utils/inference_queue.py.

Usage:
  python scripts/inference-queue.py submit <model> <request-body.json> [--deadline now|<ISO 8601 with offset>]
  python scripts/inference-queue.py drain          # the timer's job, every minute
  python scripts/inference-queue.py unload-idle    # one pass of the idle sweep alone
  python scripts/inference-queue.py status         # counts per state and model, the last error
  python scripts/inference-queue.py abandon --created-before <ISO 8601 with offset>
                                                   # mark older queued rows abandoned; nothing is deleted

Exit codes: 0 done, also when another drain holds the lock and when the host is unreachable below both alert thresholds (the pass is deferred); 1 a load, unload or health call of a reachable host failed (the rows stay queued), a queued row has waited 15 minutes while the host is unreachable, the host has been unreachable for 60 minutes, or the queue store is unusable; 2 refused (not Lemonade, bad input).
"""

import argparse
import json
import sqlite3
import sys
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.utils.colors import BOLD, CYAN, GRAY, GREEN, RED, RESET, YELLOW  # noqa: E402
from scripts.utils import inference_queue as iq  # noqa: E402
from scripts.utils.inference_host import InferenceHostUnavailable  # noqa: E402
from scripts.utils.workspace import get_default_tz  # noqa: E402


def _server() -> iq.Server:
    return iq.Server.resolve()


def cmd_submit(args: argparse.Namespace) -> int:
    try:
        body = json.loads(args.body.read_text(encoding="utf-8"))
        deadline = iq.parse_deadline(args.deadline)
    except (OSError, ValueError) as exc:
        print(f"{RED}inference-queue: {exc}{RESET}", file=sys.stderr)
        return 2
    if not isinstance(body, dict):
        print(f"{RED}inference-queue: the request body must be a JSON object{RESET}", file=sys.stderr)
        return 2
    try:
        _server()
    except iq.QueueRefused as exc:
        print(f"{RED}inference-queue: {exc}{RESET}", file=sys.stderr)
        return 2
    except (InferenceHostUnavailable, ValueError) as exc:
        # The row is not written: a queue entry for a host nobody can reach
        # would be served by no drain either.
        print(f"{RED}inference-queue: {exc}{RESET}", file=sys.stderr)
        return 1
    conn = iq.connect()
    try:
        row_id = iq.insert(conn, args.model, dict(body, model=args.model), deadline)
    finally:
        conn.close()
    print(row_id)
    return 0


def _store_unusable(exc: BaseException) -> int:
    """Print why the queue store cannot be used; exit 1, since an unreadable store is no evidence of an empty queue."""
    print(f"{RED}inference-queue: queue store unusable: {exc}{RESET}", file=sys.stderr)
    return 1


def _unreachable_verdict(exc: InferenceHostUnavailable, now: datetime, since: str,
                         oldest: str | None, queued: int) -> int:
    """Defer (0) below both alert thresholds, else fail (1) with the reason (HOS-480)."""
    streak = now - datetime.fromisoformat(since)
    n = iq.whole_minutes(streak)
    if oldest is not None:
        age = now - datetime.fromisoformat(oldest)
        if age >= iq.WAIT_ALERT and streak >= iq.OBSERVATION_GAP:
            print(f"{RED}inference-queue: waiting work: oldest queued row {iq.whole_minutes(age)} min old, "
                  f"{queued} row(s) queued; host unreachable for {n} min ({exc}){RESET}", file=sys.stderr)
            return 1
    if streak >= iq.OUTAGE_ALERT:
        if oldest is not None:
            age = iq.whole_minutes(now - datetime.fromisoformat(oldest))
            print(f"{RED}inference-queue: host outage: unreachable for {n} min, {queued} row(s) queued, "
                  f"oldest {age} min ({exc}){RESET}", file=sys.stderr)
        else:
            print(f"{RED}inference-queue: host outage: unreachable for {n} min, queue empty ({exc}){RESET}",
                  file=sys.stderr)
        return 1
    print(f"deferred: {exc}; unreachable {n} min, {queued} row(s) queued")
    return 0


def _locked_pass(run) -> int:
    """Run `run(conn, server)` under the drain lock; the shared shape of drain and unload-idle.

    A host that does not answer is recorded in the store's `health` row and the
    pass defers, exit 0, until a queued row has waited WAIT_ALERT or the outage
    has lasted OUTAGE_ALERT (HOS-480); the idle sweep is skipped then.
    """
    unreachable = None
    try:
        server = _server()
    except iq.QueueRefused as exc:
        print(f"{RED}inference-queue: {exc}{RESET}", file=sys.stderr)
        return 2
    except InferenceHostUnavailable as exc:
        unreachable = exc
    except ValueError as exc:
        print(f"{RED}inference-queue: {exc}{RESET}", file=sys.stderr)
        return 1
    with ExitStack() as stack:
        try:
            directory = iq.store_dir()
            held = stack.enter_context(iq.drain_lock(directory))
        except (sqlite3.Error, OSError) as exc:
            return _store_unusable(exc)
        if not held:
            print("another drain is running")
            return 0
        try:
            conn = iq.connect(directory)
        except (sqlite3.Error, OSError) as exc:
            return _store_unusable(exc)
        stack.callback(conn.close)
        if unreachable is not None:
            now = datetime.now(timezone.utc)
            try:
                since = iq.note_unreachable(conn, now)
                oldest = iq.oldest_queued(conn)
                queued = iq.queued_count(conn)
            except (sqlite3.Error, OSError) as exc:
                return _store_unusable(exc)
            return _unreachable_verdict(unreachable, now, since, oldest, queued)
        try:
            iq.note_reachable(conn, datetime.now(timezone.utc))
        except (sqlite3.Error, OSError) as exc:
            return _store_unusable(exc)
        try:
            unloaded = run(conn, server)
        except iq.ServerError as exc:
            # Recorded again after the pass, so a long reachable pass is not
            # later read as a sleep gap.
            try:
                iq.note_reachable(conn, datetime.now(timezone.utc))
            except (sqlite3.Error, OSError) as store_exc:
                _store_unusable(store_exc)
            print(f"{RED}inference-queue: {exc}; the rows stay queued{RESET}", file=sys.stderr)
            return 1
        try:
            iq.note_reachable(conn, datetime.now(timezone.utc))
        except (sqlite3.Error, OSError) as exc:
            return _store_unusable(exc)
    print(f"{GREEN}unloaded{RESET} {', '.join(unloaded)}" if unloaded
          else f"{GRAY}nothing unloaded{RESET}")
    return 0


def cmd_drain(_args: argparse.Namespace) -> int:
    return _locked_pass(iq.drain)


def cmd_unload_idle(_args: argparse.Namespace) -> int:
    return _locked_pass(iq.unload_idle)


def cmd_status(_args: argparse.Namespace) -> int:
    conn = iq.connect()
    try:
        report = iq.status(conn)
        health = iq.read_health(conn)
        oldest = iq.oldest_queued(conn)
    finally:
        conn.close()
    if not report["counts"]:
        print(f"{GRAY}the queue is empty{RESET}")
    for row in report["counts"]:
        colour = {"queued": YELLOW, "running": CYAN, "done": GREEN, "failed": RED,
                  "abandoned": GRAY}.get(row["state"], "")
        print(f"  {row['model']:<40} {colour}{row['state']:<9}{RESET} {row['n']}")
    last = report["last_error"]
    if last:
        print(f"{BOLD}last error{RESET} row {last['id']} ({last['model']}, {last['finished']}): {last['error']}")
    now = datetime.now(timezone.utc)
    tz = get_default_tz()

    def local(stored: str) -> str:
        return datetime.fromisoformat(stored).astimezone(tz).strftime("%Y-%m-%d %H:%M")

    if health is None or health["last_probe"] is None:
        print("host: unknown (no probe recorded)")
    elif health["unreachable_since"] is None:
        print(f"host: reachable (last probe {local(health['last_probe'])})")
    else:
        since = health["unreachable_since"]
        minutes = iq.whole_minutes(now - datetime.fromisoformat(since))
        print(f"host: unreachable since {local(since)} ({minutes} min, last probe {local(health['last_probe'])})")
    if oldest is not None:
        print(f"oldest queued: {local(oldest)} ({iq.whole_minutes(now - datetime.fromisoformat(oldest))} min)")
    return 0


def cmd_abandon(args: argparse.Namespace) -> int:
    try:
        moment = iq.parse_deadline(args.created_before)
    except ValueError as exc:
        print(f"{RED}inference-queue: {exc}{RESET}", file=sys.stderr)
        return 2
    conn = iq.connect()
    try:
        ids = iq.abandon_before(conn, moment)
    finally:
        conn.close()
    print(f"abandoned {len(ids)} row(s): {', '.join(str(i) for i in ids)}" if ids else "abandoned 0 row(s)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("submit", help="queue one request; prints the new row id")
    p.add_argument("model")
    p.add_argument("body", type=Path, help="file holding the chat request body (JSON object)")
    p.add_argument("--deadline", default="now", help="'now' or ISO 8601 with an offset (default now)")
    p.set_defaults(func=cmd_submit)
    sub.add_parser("drain", help="serve every queued row, then unload the idle").set_defaults(func=cmd_drain)
    sub.add_parser("unload-idle", help="one pass of the idle sweep alone").set_defaults(func=cmd_unload_idle)
    sub.add_parser("status", help="counts per state and model, the last error").set_defaults(func=cmd_status)
    p = sub.add_parser("abandon", help="mark every queued row created before a moment abandoned")
    p.add_argument("--created-before", required=True, help="ISO 8601 with an offset")
    p.set_defaults(func=cmd_abandon)
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
