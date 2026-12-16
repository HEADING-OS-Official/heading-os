#!/usr/bin/env python3
"""telegram-bridge.py - alerts to the operator's private chat with his notification bot (HOS-408, HOS-432).

Usage:

    .venv/bin/python scripts/telegram-bridge.py daemon             # the loop; HELM only, run by the unit
    .venv/bin/python scripts/telegram-bridge.py run-once           # one cycle; HELM only
    .venv/bin/python scripts/telegram-bridge.py run-once --dry-run # print what the cycle would send; HELM only
    .venv/bin/python scripts/telegram-bridge.py status             # state from the store; no network call
    .venv/bin/python scripts/telegram-bridge.py off                # the kill switch: nothing is sent; HELM only
    .venv/bin/python scripts/telegram-bridge.py on                 # remove it; HELM only, on the machine
    .venv/bin/python scripts/telegram-bridge.py journal -n 20      # the last lines of the alert journal

What it does. The operator decided on 2026-11-26 (HOS-432) that he acts in the
Herdr Mobile app and that Telegram only tells him when to open it. So the
bridge sends plain alerts to one chat, his private chat with the bot of
TELEGRAM_NOTIFY_BOT_TOKEN, and nothing else: it reads no Telegram update and
types nothing into any session. Every alert opens with the session name
("HELM" or the yard folder) and A1 to A3 end with "Open Herdr to answer.":

A1. A permission prompt or a choice menu on a session's screen, HELM or a yard,
    under either Herdr version, read from the SCREEN (`TB.parse_screen`).
A2. HELM's finished turn, unanswered for TELEGRAM_BRIDGE_IDLE_MINUTES (default
    3), whose last answer carries an action section for the operator that is
    not "nothing is waiting" (`TB.action_section`). No other answer alerts, and
    a finished yard turn never does: yards reach him through HELM. A section
    whose every line names only a push or a commit sends nothing
    (`TB.only_push_or_commit`), and an A2 whose quoted text already went out
    within the last 24 hours is journalled as suppressed instead of sent.
A3. A yard posted on an active HOS issue and waits on HELM, by `wait_label` of
    `scripts/lific-board.py`, read every TELEGRAM_BRIDGE_LIFIC_SECONDS (default
    120). An escalate alerts at once. Any other label (ready, done, answer)
    alerts only when the same newest comment still waits A3_FALLBACK_S (30
    minutes) after it was first seen, headed "unanswered 30 min"; a newer
    comment restarts that clock. One alert per issue and newest comment, never
    for what the first read found.

A4, the relay that stopped, is sent by `scripts/herdr-relay.py` itself.

One alert when an A1 or A2 episode starts, and by default no repeat reminder
(operator decision 2026-12-04, HOS-477; the default since HOS-573).
TELEGRAM_BRIDGE_REMIND_MINUTES set to 1 to 1440 brings back one reminder when
the same episode still stands that many minutes after its alert; 0, unset or
not a number means none. An episode ends the first cycle its condition is not
seen. Setting
TELEGRAM_BRIDGE_SESSION_ALERTS to off, false, 0 or no stops A1 and A2 (for
when Herdr Mobile ships its own notifications) and leaves A3. The kill switch,
a file `off` in `runtime:telegram-bridge/state` made by `off` in HELM, stops
everything the bridge sends and is checked immediately before each send.

Everything goes to TELEGRAM_BRIDGE_OPERATOR_ID, refused unless it is one of
`telegram_notify.own_targets()`: the operator's own sink
(`.claude/rules/lethal-trifecta.md`, first exception). The alert journal is
`alerts.jsonl` under `runtime:telegram-bridge/logs`, never pruned.

It starts only on the operator's word (M004), in HELM, by the unit
`scripts/templates/systemd/telegram-bridge.service`; it refuses to start with
a webhook set or without its registry rows.

Exit codes: 0 ok; 2 refused (a yard, not the main clone, bad arguments);
3 another instance holds the start lock; 4 not configured (token, operator id,
own sink, webhook, registry row).
"""
from __future__ import annotations

import argparse
import fcntl
import importlib.util
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WORKSPACE))

from scripts.utils import herdr_agent as HA  # noqa: E402
from scripts.utils import telegram_bridge as TB  # noqa: E402

logger = logging.getLogger("telegram-bridge")

EXIT_REFUSED, EXIT_RUNNING, EXIT_UNCONFIGURED = 2, 3, 4
POLL_INTERVAL_S = 5
#: A non-escalate A3 wait alerts only after standing this long (bot audit 2026-12-04, rec 1).
A3_FALLBACK_S = 1800
#: An A2 whose quoted text went out this recently is not sent again (rec 4).
A2_REPEAT_S = 86400
#: A session in one of these states is waiting, not working.
WAIT_STATES = ("idle", "done", "blocked")
#: A finished turn: the states A2 reads.
TURN_DONE_STATES = ("idle", "done")
#: A yard in one of these states is idle for `wait_label` (lific-board's YARD_IDLE).
YARD_IDLE_STATES = ("idle", "done")
KILL_SWITCH = "off"
PID_FILE, START_LOCK = "daemon.pid", "daemon.lock"
ALERT_JOURNAL = "alerts.jsonl"
LIFIC_PROJECT = "HOS"


# ============================================================
# Paths
# ============================================================

def _runtime_dir(env_var: str, name: str, *, create: bool) -> Path:
    """The override directory when `env_var` is set, else the registry name."""
    override = os.environ.get(env_var, "").strip()
    if override:
        path = Path(override)
        if create:
            path.mkdir(parents=True, exist_ok=True)
        return path
    from scripts.utils.data_path import data_path, data_write_dir
    if name == "runtime:telegram-bridge/state":
        return (data_write_dir if create else data_path)("runtime:telegram-bridge/state")
    return (data_write_dir if create else data_path)("runtime:telegram-bridge/logs")


def state_dir(*, create: bool) -> Path:
    return _runtime_dir("TELEGRAM_BRIDGE_STATE_DIR", "runtime:telegram-bridge/state", create=create)


def log_dir(*, create: bool) -> Path:
    return _runtime_dir("TELEGRAM_BRIDGE_LOG_DIR", "runtime:telegram-bridge/logs", create=create)


def kill_switch_on() -> bool:
    """True when the switch file exists, or when the state directory cannot be read: fail closed."""
    try:
        return (state_dir(create=False) / KILL_SWITCH).exists()
    except Exception as exc:  # noqa: BLE001 - logged, and means "do not send"
        logger.warning("telegram-bridge: kill switch unreadable (%s); treated as on", exc)
        return True


def _append_line(path: Path, record: dict) -> None:
    """One JSON line by one `os.write` on an O_APPEND file; OSError on a failed or short write."""
    blob = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        written = os.write(fd, blob)
    finally:
        os.close(fd)
    if written != len(blob):
        raise OSError(f"{path.name} wrote {written} of {len(blob)} bytes")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


# ============================================================
# The Herdr side, behind one object so a fixture run can replace it
# ============================================================

class HerdrSeam:
    """The calls the bridge makes into Herdr, all through `scripts/utils/herdr_agent.py`; all read only."""

    sessions = staticmethod(HA.all_sessions)
    status = staticmethod(HA.pane_status)
    screen = staticmethod(HA.screen_text)

    @staticmethod
    def checkout(record: dict) -> Path | None:
        pane = record.get("pane_id") or ""
        return HA.pane_checkout(pane) if pane else None


def _transcript_for(record: dict, checkout: Path, is_helm: bool) -> tuple[Path | None, str | None]:
    """(transcript, incarnation) for one session; (None, None) when it cannot be told.

    HELM is read the way a yard is.
    TUI yard: the `agent_session` uuid herdr reports. herdr-core yard: the
    newest transcript of the checkout (hc reports no session id,
    `herdr_agent.py:63-64`; one session per checkout, as the relay accepts).
    """
    from scripts.utils.checkpoint_paths import transcript_dir
    directory = transcript_dir(checkout)
    if directory is None or not directory.is_dir():
        return None, None
    session = record.get("agent_session")
    if isinstance(session, dict) and session.get("kind") == "id" and session.get("value"):
        path = directory / f"{session['value']}.jsonl"
        return (path, session["value"]) if path.is_file() else (None, None)
    newest = max(directory.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, default=None)
    return (newest, newest.stem) if newest else (None, None)


# ============================================================
# The Lific side (A3), through scripts/lific-board.py
# ============================================================

def _lific_board():
    """`scripts/lific-board.py` by path (its name has a hyphen): its client and predicate, not copies."""
    spec = importlib.util.spec_from_file_location("lific_board_for_bridge",
                                                  WORKSPACE / "scripts" / "lific-board.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _brief_yard(board, comments: list) -> str | None:
    """The `Yard:` line of the issue's newest brief record, as `answer_state` reads it."""
    briefs = [c for c in comments if isinstance(c, dict)
              and (board.dossier_record(str(c.get("content", ""))) or {}).get("event") == "brief"]
    brief = max(briefs, key=lambda c: c.get("seq") or 0, default=None)
    for line in str((brief or {}).get("content", "")).splitlines():
        if line.strip().startswith("Yard:"):
            return line.strip()[len("Yard:"):].strip() or None
    return None


def lific_waits(known_idle: dict[str, bool]) -> list[dict]:
    """Every active HOS issue whose newest comment waits on HELM, by `wait_label`.

    `collect()` names the candidates (its waiting list and its done requests);
    each is then judged by `wait_label` over its comments. `yard_idle` answers
    from the bridge's own reading of the yard's session when it has one
    (`known_idle`, by yard folder name), else from lific-board's
    `herdr_yard_idle()`. The reason: under systemd there is no HC_TERMINAL_ID,
    so `herdr_yard_idle()` cannot list herdr-core yards and would call every
    yard comment newer than the brief "answer (yard pane unknown)", a working
    yard's "taken" comment included (read from lific-board.py's own docstring
    and code on 2026-11-26; NOT MEASURED under the unit).
    """
    board = _lific_board()
    data = board.collect(LIFIC_PROJECT)
    candidates = ({w["identifier"] for w in data.get("waiting_on_helm", [])}
                  | {c["identifier"] for c in data.get("close_requests", [])})
    fallback = board.herdr_yard_idle()

    def yard_idle(name: str | None) -> bool | None:
        return known_idle[name] if name in known_idle else fallback(name)

    waits = []
    for ident in sorted(candidates):
        comments = board._all_comments(ident)
        label = board.wait_label(comments, yard_idle)
        if label is None:
            continue
        newest = board.newest_comment(comments) or {}
        first = next((ln.strip() for ln in str(newest.get("content", "")).splitlines() if ln.strip()), "")
        waits.append({"issue": ident, "seq": int(newest.get("seq") or 0), "label": label,
                      "yard": _brief_yard(board, comments) or ident, "first_line": first})
    return waits


# ============================================================
# The bridge
# ============================================================

class Bridge:
    """One store, one bot, one Herdr seam; `cycle()` is the whole loop body. It only sends."""

    def __init__(self, store: TB.Store, bot, herdr, *, operator_id: int, helm: Path,
                 idle_minutes: int = TB.DEFAULT_IDLE_MINUTES,
                 remind_minutes: int = TB.DEFAULT_REMIND_MINUTES,
                 lific_seconds: int = TB.DEFAULT_LIFIC_SECONDS, session_alerts: bool = True,
                 clock=time.time, transcript_for=_transcript_for, lific=lific_waits,
                 dry_run: bool = False, out=print):
        self.store, self.bot, self.herdr = store, bot, herdr
        self.chat = operator_id
        self.helm = helm.resolve()
        self.idle_s = idle_minutes * 60
        self.remind_s = remind_minutes * 60
        self.lific_s = lific_seconds
        self.session_alerts = session_alerts
        self.clock = clock
        self.transcript_for = transcript_for
        self.lific = lific
        self.dry_run = dry_run
        self.out = out
        self.journal = None if dry_run else log_dir(create=True) / ALERT_JOURNAL
        self._lific_at: float | None = None
        self._yard_idle: dict[str, bool] = {}

    # ---------- sending ----------
    def log(self, event: str, kind: str, session: str, text: str) -> None:
        """One line in the alert journal: at, event (alert, reminder, suppressed, refused, failed), kind, session, text."""
        if self.journal is None:
            return
        try:
            _append_line(self.journal, {"at": _now_iso(), "event": event, "kind": kind,
                                        "session": session, "text": text})
        except OSError as exc:
            logger.error("telegram-bridge: alert journal not written: %s", exc)

    def send(self, event: str, kind: str, session: str, text: str) -> bool:
        """Send one alert or reminder to the operator's chat; True when it went out (or would, dry)."""
        if kill_switch_on():
            self.log("refused", kind, session, text)
            if self.dry_run:
                self.out(f"[dry-run] kill switch on, not sent: {kind} {event} for {session}")
            return False
        if self.dry_run:
            self.out(f"[dry-run] would send {kind} {event} for {session}:\n{text}\n")
            return True
        try:
            self.bot.send_message(self.chat, text, parse_mode=None)
        except Exception as exc:  # noqa: BLE001 - logged and journalled; tried again next cycle
            logger.warning("telegram-bridge: send to the operator failed: %s", exc)
            self.log("failed", kind, session, text)
            return False
        self.log(event, kind, session, text)
        return True

    # ---------- sessions ----------
    def refresh_sessions(self) -> dict[str, dict]:
        """Discover sessions, record new ones, close gone ones, reset a restarted one."""
        try:
            records, unreadable = self.herdr.sessions()
        except Exception as exc:  # noqa: BLE001 - neither version answered: change nothing
            logger.warning("telegram-bridge: no session list: %s", exc)
            return {}
        live: dict[str, dict] = {}
        now = self.clock()
        for rec in records:
            if rec.get("agent") != "claude" or not rec.get("pane_id"):
                continue
            try:
                checkout = self.herdr.checkout(rec)
            except Exception as exc:  # noqa: BLE001 - this session is skipped this cycle
                logger.info("telegram-bridge: no checkout for %s: %s", rec.get("pane_id"), exc)
                continue
            if checkout is None:
                continue
            checkout = Path(checkout).resolve()
            is_helm = checkout == self.helm
            key = f"{rec['backend']}:{rec['pane_id']}:{checkout}"
            transcript, incarnation = self.transcript_for(rec, checkout, is_helm)
            live[key] = {**rec, "key": key, "checkout": checkout, "is_helm": is_helm,
                         "name": "HELM" if is_helm else checkout.name,
                         "transcript": transcript, "incarnation": incarnation}
        for row in self.store.sessions():
            if row["key"] in live or row["backend"] in unreadable:
                continue
            self.store.upsert_session(row["key"], closed_at=now, waiting_since=None, **TB.NO_EPISODE)
        for key, entry in live.items():
            row = self.store.session(key)
            if row is None or row["closed_at"] is not None:
                self.store.upsert_session(key, name=entry["name"], backend=entry["backend"],
                                          pane=entry["pane_id"], checkout=str(entry["checkout"]),
                                          incarnation=entry["incarnation"], is_helm=int(entry["is_helm"]),
                                          seen_at=now, closed_at=None, waiting_since=None,
                                          **TB.NO_EPISODE)
                continue
            incarnation = entry["incarnation"]
            if incarnation and row["incarnation"] and incarnation != row["incarnation"]:
                # A new Claude session in the same pane: nothing of the old one carries over.
                self.store.upsert_session(key, incarnation=incarnation, waiting_since=None,
                                          **TB.NO_EPISODE)
            elif incarnation and not row["incarnation"]:
                self.store.upsert_session(key, incarnation=incarnation)
            self.store.upsert_session(key, seen_at=now)
        return live

    # ---------- A1 and A2 ----------
    def _condition(self, row, target, status: str, now: float):
        """`(kind, digest, headline, quote)` for what this session waits on, None, or "unknown"."""
        try:
            menu = TB.parse_screen(self.herdr.screen(target["pane_id"]))
        except Exception as exc:  # noqa: BLE001 - unknown screen: the episode is left as it is
            logger.info("telegram-bridge: screen of %s unreadable: %s", row["key"], exc)
            return "unknown"
        if menu is not None:
            what = "a permission prompt" if menu.kind == "permission" else "a choice on screen"
            return "A1", menu.digest, what, menu.quote()
        if not row["is_helm"] or status not in TURN_DONE_STATES:
            return None
        if now - row["waiting_since"] < self.idle_s:
            return None
        transcript = target.get("transcript")
        if target.get("incarnation") is None or not transcript or not Path(transcript).is_file():
            return None   # transcript or session unknown: nothing quoted (fail closed)
        _turn, answer = TB.last_turn(Path(transcript))
        body = TB.action_section(answer)
        if body is None:
            return None
        if TB.only_push_or_commit(body):
            return None   # a push or commit alone waits on his word anyway (rec 2)
        return "A2", TB.digest("\n".join(body)), "it asks you", body[:TB.QUOTE_LINES]

    def watch(self, live: dict[str, dict]) -> None:
        now = self.clock()
        self._yard_idle = {}
        for key, target in live.items():
            row = self.store.session(key)
            if row is None or row["closed_at"] is not None:
                continue
            try:
                status = self.herdr.status(target["pane_id"])
            except Exception as exc:  # noqa: BLE001 - unknown state: nothing sent, nothing closed
                logger.info("telegram-bridge: status of %s unreadable: %s", key, exc)
                continue
            if not row["is_helm"]:
                self._yard_idle[row["name"]] = status in YARD_IDLE_STATES
            if status not in WAIT_STATES:
                if row["waiting_since"] is not None or row["episode_digest"] is not None:
                    self.store.upsert_session(key, waiting_since=None, **TB.NO_EPISODE)
                continue
            if row["waiting_since"] is None:
                self.store.upsert_session(key, waiting_since=now)
                row = self.store.session(key)
            found = self._condition(row, target, status, now)
            if found == "unknown":
                continue
            if found is None:
                if row["episode_digest"] is not None:
                    self.store.upsert_session(key, **TB.NO_EPISODE)
                continue
            kind, digest, what, quote = found
            if digest != row["episode_digest"]:
                fields = {"episode_digest": digest, "alerted_at": None, "reminded_at": None}
                if kind == "A1":
                    fields["waiting_since"] = now   # a dialog waits from when it was first seen
                self.store.upsert_session(key, **fields)
                row = self.store.session(key)
            if not self.session_alerts:
                continue
            wait = TB.minutes(now - row["waiting_since"])
            if row["alerted_at"] is None:
                text = TB.alert_text(row["name"], f"Waiting for you {wait} min: {what}.", quote)
                if kind == "A2":
                    sent_at = self.store.a2_sent_at(digest)
                    if sent_at is not None and now - sent_at < A2_REPEAT_S:
                        # The same request already went out today: no alert, no reminder (rec 4).
                        self.store.upsert_session(key, alerted_at=now, reminded_at=now)
                        self.log("suppressed", "A2", row["name"], text)
                        continue
                if self.send("alert", kind, row["name"], text):
                    self.store.upsert_session(key, alerted_at=now)
                    if kind == "A2":
                        self.store.mark_a2_sent(digest, now)
            elif (self.remind_s > 0 and row["reminded_at"] is None
                  and now - row["alerted_at"] >= self.remind_s):
                text = TB.alert_text(row["name"], f"Reminder: still waiting for you, {wait} min: {what}.",
                                     quote)
                if self.send("reminder", kind, row["name"], text):
                    self.store.upsert_session(key, reminded_at=now)

    # ---------- A3 ----------
    def poll_lific(self) -> None:
        now = self.clock()
        if self._lific_at is not None and now - self._lific_at < self.lific_s:
            return
        self._lific_at = now
        try:
            waits = self.lific(dict(self._yard_idle))
        except Exception as exc:  # noqa: BLE001 - Lific or Herdr unreadable: tried at the next poll
            logger.warning("telegram-bridge: Lific board not read: %s", exc)
            return
        if not self.store.lific_primed():
            # The first read records what already waits and alerts on nothing.
            for wait in waits:
                seen = self.store.lific_seen(wait["issue"])
                if seen is None or seen["seq"] != wait["seq"]:
                    self.store.mark_lific(wait["issue"], wait["seq"], wait["label"], now)
            self.store.put("lific_primed", "1")
            return
        pending = {r["issue"]: r for r in self.store.lific_pending_rows()}
        for wait in waits:
            issue, seq, label = wait["issue"], wait["seq"], wait["label"]
            seen = self.store.lific_seen(issue)
            if seen is not None and seen["seq"] == seq:
                self.store.drop_lific_pending(issue)   # already alerted
                continue
            quote = [wait["first_line"]] if wait["first_line"] else []
            if label == "escalate":
                self.store.drop_lific_pending(issue)
                text = TB.alert_text(wait["yard"], f"{issue}: {label}", quote)
                if self.send("alert", "A3", wait["yard"], text):
                    self.store.mark_lific(issue, seq, label, now)
                continue
            row = pending.get(issue)
            if row is None or row["seq"] != seq:
                # Seen for the first time at this comment: the 30-minute clock starts (rec 1).
                self.store.set_lific_pending(issue, seq, label, now)
                continue
            if now - row["first_seen"] < A3_FALLBACK_S:
                continue
            text = TB.alert_text(wait["yard"], f"{issue}: {label}, unanswered 30 min", quote)
            if self.send("alert", "A3", wait["yard"], text):
                self.store.mark_lific(issue, seq, label, now)
                self.store.drop_lific_pending(issue)
            # A failed send or the kill switch keeps the row: the next poll retries.
        waiting = {w["issue"] for w in waits}
        for issue in pending:
            if issue not in waiting:
                self.store.drop_lific_pending(issue)

    # ---------- the loop ----------
    def cycle(self) -> None:
        if kill_switch_on():
            return   # nothing is sent and no episode moves while the switch is on
        live = self.refresh_sessions()
        self.watch(live)
        self.poll_lific()


# ============================================================
# Configuration and the CLI
# ============================================================

def _refuse_in_yard(what: str) -> None:
    if os.environ.get("HEADING_OS_YARD"):
        print(f"telegram-bridge: REFUSED. {what} runs in HELM only; this session carries "
              f"HEADING_OS_YARD. Nothing started.", file=sys.stderr)
        sys.exit(EXIT_REFUSED)
    from scripts.utils.clone_guard import require_main_clone
    require_main_clone(__file__)


def _int_env(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        logger.warning("telegram-bridge: %s is not a number; using %d", name, default)
        value = default
    return max(low, min(value, high))


def _config() -> dict:
    """Token, operator id and the settings from the environment; exit 4 when unusable."""
    from scripts.utils.paths import load_env
    from scripts.utils.telegram_notify import own_targets
    load_env()
    token = os.environ.get("TELEGRAM_NOTIFY_BOT_TOKEN", "").strip()
    raw = os.environ.get("TELEGRAM_BRIDGE_OPERATOR_ID", "").strip()
    if not token or not raw.isdigit():
        print("telegram-bridge: TELEGRAM_NOTIFY_BOT_TOKEN and TELEGRAM_BRIDGE_OPERATOR_ID "
              "(his numeric user id) must be set in .env.", file=sys.stderr)
        sys.exit(EXIT_UNCONFIGURED)
    if raw not in own_targets():
        print("telegram-bridge: TELEGRAM_BRIDGE_OPERATOR_ID is not one of the operator's own "
              "sinks (HEADING_OS_SELF_TELEGRAM_TARGET or a *_TELEGRAM_TARGET); nothing will "
              "be sent to it.", file=sys.stderr)
        sys.exit(EXIT_UNCONFIGURED)
    return {
        "token": token, "operator_id": int(raw),
        "idle_minutes": _int_env("TELEGRAM_BRIDGE_IDLE_MINUTES", TB.DEFAULT_IDLE_MINUTES, 1, 120),
        "remind_minutes": _int_env("TELEGRAM_BRIDGE_REMIND_MINUTES", TB.DEFAULT_REMIND_MINUTES, 0, 1440),
        "lific_seconds": _int_env("TELEGRAM_BRIDGE_LIFIC_SECONDS", TB.DEFAULT_LIFIC_SECONDS, 30, 3600),
        "session_alerts": TB.session_alerts_enabled(os.environ.get("TELEGRAM_BRIDGE_SESSION_ALERTS")),
    }


def _bot(token: str):
    from scripts.utils.telegram_bot import TelegramBot
    return TelegramBot(token, on_error=lambda m: logger.warning("telegram-bridge: %s", m))


def _preflight(bot) -> None:
    """The token answers getMe and no webhook is set; exit 4 otherwise."""
    me = bot.get_me()
    if not isinstance(me, dict) or not me.get("id"):
        print("telegram-bridge: getMe gave no bot for TELEGRAM_NOTIFY_BOT_TOKEN. Nothing started.",
              file=sys.stderr)
        sys.exit(EXIT_UNCONFIGURED)
    hook = bot.get_webhook_info()
    if isinstance(hook, dict) and hook.get("url"):
        print("telegram-bridge: a webhook is set on this bot. Nothing started.", file=sys.stderr)
        sys.exit(EXIT_UNCONFIGURED)


def _store_path(create: bool) -> Path:
    try:
        directory = state_dir(create=create)
    except Exception as exc:  # noqa: BLE001 - the registry row is missing: say so
        print(f"telegram-bridge: no state directory ({exc}). The data registry needs the "
              f"`telegram-bridge` rows first.", file=sys.stderr)
        sys.exit(EXIT_UNCONFIGURED)
    return directory / "bridge.db"


def _setup_logging() -> None:
    from scripts.utils import tracing
    from scripts.utils.trace_filter import attach
    tracing.mint()
    logger.addHandler(logging.StreamHandler(sys.stderr))   # journald, through the unit
    logger.propagate = False
    attach(logger)
    logger.setLevel(logging.INFO)


def _start_lock(sdir: Path):
    """The start lock, held for the life of the process, or None when another instance holds it.

    The daemon and `run-once` both take it, so a manual cycle never runs beside
    the daemon and one episode is never alerted twice.
    """
    handle = (sdir / START_LOCK).open("w", encoding="utf-8")  # noqa: SIM115 - held for the life
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        print("telegram-bridge: another instance holds the start lock. Nothing done.", file=sys.stderr)
        return None
    return handle


def _bridge(store: TB.Store, bot, cfg: dict, *, dry_run: bool = False) -> Bridge:
    from scripts.utils.clone_guard import main_clone_path
    return Bridge(store, bot, HerdrSeam, operator_id=cfg["operator_id"],
                  helm=main_clone_path(WORKSPACE), idle_minutes=cfg["idle_minutes"],
                  remind_minutes=cfg["remind_minutes"], lific_seconds=cfg["lific_seconds"],
                  session_alerts=cfg["session_alerts"], dry_run=dry_run)


def cmd_daemon(args) -> int:
    _refuse_in_yard("The bridge daemon")
    _setup_logging()
    cfg = _config()
    bot = _bot(cfg["token"])
    _preflight(bot)
    sdir = state_dir(create=True)
    handle = _start_lock(sdir)
    if handle is None:
        return EXIT_RUNNING
    (sdir / PID_FILE).write_text(str(os.getpid()), encoding="utf-8")
    from scripts.utils.systemd_notify import sd_notify
    bridge = _bridge(TB.Store(_store_path(create=True)), bot, cfg)
    sd_notify("READY=1", logger)
    while True:
        try:
            bridge.cycle()
        except Exception:  # noqa: BLE001 - one bad cycle never ends the daemon; logged in full
            logger.exception("telegram-bridge: cycle failed")
            time.sleep(10)
        sd_notify("WATCHDOG=1", logger)
        time.sleep(POLL_INTERVAL_S)


def cmd_run_once(args) -> int:
    _refuse_in_yard("A bridge cycle")
    _setup_logging()
    cfg = _config()
    if args.dry_run:
        # No bot and no Telegram call at all; a private copy of the store, so
        # what the daemon will alert on stays unalerted.
        store = TB.Store.in_memory_copy(_store_path(create=False))
        print(f"session alerts: {'on' if cfg['session_alerts'] else 'off'}; "
              f"kill switch: {'ON' if kill_switch_on() else 'off'}")
        _bridge(store, None, cfg, dry_run=True).cycle()
        return 0
    bot = _bot(cfg["token"])
    _preflight(bot)
    handle = _start_lock(state_dir(create=True))
    if handle is None:
        return EXIT_RUNNING
    _bridge(TB.Store(_store_path(create=True)), bot, cfg).cycle()
    return 0


def cmd_status(args) -> int:
    print(f"kill switch: {'ON (nothing is sent)' if kill_switch_on() else 'off'}")
    from scripts.utils.paths import load_env
    load_env()
    on = TB.session_alerts_enabled(os.environ.get("TELEGRAM_BRIDGE_SESSION_ALERTS"))
    print(f"session alerts (A1, A2): {'on' if on else 'off'}")
    try:
        directory = state_dir(create=False)
    except Exception as exc:  # noqa: BLE001 - reported
        print(f"state: unavailable ({exc})")
        return 0
    db = directory / "bridge.db"
    if not db.is_file():
        print(f"state: no store yet at {db}")
    else:
        store = TB.Store(db)

        def at(value) -> str:
            return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds") if value else "-"

        for r in store.sessions():
            episode = ("none" if r["episode_digest"] is None
                       else f"alerted at {at(r['alerted_at'])}, reminded at {at(r['reminded_at'])}")
            print(f"  {r['name']:<32} {r['backend']:<4} {r['pane']:<8} episode: {episode}")
        store.close()
    journal = _journal_path()
    lines = journal.read_text(encoding="utf-8").splitlines()[-5:] if journal and journal.is_file() else []
    print("last alerts:" + ("" if lines else " none"))
    for line in lines:
        print(f"  {line}")
    return 0


def cmd_off(args) -> int:
    _refuse_in_yard("The kill switch")   # it changes what a live daemon does (M029.1)
    path = state_dir(create=True) / KILL_SWITCH
    path.write_text(f"set {_now_iso()} by telegram-bridge.py off\n", encoding="utf-8")
    print(f"kill switch ON: {path}. Nothing is sent until `on` in HELM.")
    return 0


def cmd_on(args) -> int:
    _refuse_in_yard("Removing the kill switch")
    path = state_dir(create=False) / KILL_SWITCH
    if path.exists():
        path.unlink()
    print("kill switch off.")
    return 0


def _journal_path() -> Path | None:
    try:
        return log_dir(create=False) / ALERT_JOURNAL
    except Exception as exc:  # noqa: BLE001 - reported by the caller as no journal
        print(f"telegram-bridge: no log directory ({exc})", file=sys.stderr)
        return None


def cmd_journal(args) -> int:
    path = _journal_path()
    if path is None or not path.is_file():
        print("no alert journal yet")
        return 0
    for line in path.read_text(encoding="utf-8").splitlines()[-args.n:]:
        print(line)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="telegram-bridge.py", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("daemon", help="the loop (HELM only; the unit runs it)")
    r = sub.add_parser("run-once", help="one cycle (HELM only)")
    r.add_argument("--dry-run", action="store_true",
                   help="print each alert the cycle would send; no Telegram send, the store untouched")
    sub.add_parser("status", help="kill switch, session-alerts setting, sessions, last alerts")
    sub.add_parser("off", help="kill switch on: nothing is sent (HELM only)")
    sub.add_parser("on", help="kill switch off (HELM only)")
    j = sub.add_parser("journal", help="the last lines of the alert journal")
    j.add_argument("-n", type=int, default=20)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    return {"daemon": cmd_daemon, "run-once": cmd_run_once, "status": cmd_status, "off": cmd_off,
            "on": cmd_on, "journal": cmd_journal}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
