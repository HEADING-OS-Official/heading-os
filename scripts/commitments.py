#!/usr/bin/env python3
"""The commitments register: promises made by and to the operator (HOS-440).

Reads the operator's own mail cache, Telegram direct chats and groups, and
Mattermost channels, and the meeting transcripts `scripts/meeting-loop.py`
writes (source `meeting`, HOS-441), READ ONLY, and asks the LOCAL model, through the one
inference queue (`scripts/utils/inference_queue.py`, Lemonade only), which
messages carry a promise. The register is one SQLite file, `commitments.db`,
under the registry name `commitments`.

Usage:
    commitments.py extract [--source mail|telegram|mattermost|meeting] [--since ISO-DATE] [--dry-run]
    commitments.py list [--all]
    commitments.py done <C-id>
    commitments.py review
    commitments.py review --live
    commitments.py review keep <R-id>
    commitments.py review drop <R-id>
    commitments.py anon run --date YYYY-MM-DD [--source S] [--dry-run] [--no-model]
    commitments.py anon sample N (--date D | --since D --until D) [--seed S]

A plain `extract` (no --source, as commitments.timer runs it) reads mail, telegram
and mattermost only: meeting transcription was switched off on 2026-12-02 (HOS-470).
The meeting source runs only when named, `extract --source meeting`.

The pipeline is the one bench round 4 measured (recall 0.78, precision 0.88,
2026-11-28, background only): a WIDE pass lists every possible promise, a
CONFIRM pass under a JSON schema gives one verdict per candidate. Both prompts
are files beside this script (`scripts/prompts/commitments-*.txt`), filled with
the operator's identity from `get_operator()`.

One exchange per new message: the message plus up to six earlier messages of
the same chat or thread from the previous 72 hours (Telegram, Mattermost), or
one mail with its quoted history. A mail accepting a meeting invitation is
written by rule with no model call (HOS-440 change HOS-453): attend the meeting,
due on its date in the calendar cache. An exchange whose answer arrived and could
not be parsed is retried on the next run, up to three attempts, and is then settled
as malformed. An exchange whose answer never arrived (the call returned None: a
timeout, a failed model call, a failed load) spends no attempt: it is counted as
unanswered, named on stderr, and tried again on every run while its source still
returns it (HOS-531).

A short quote (three words or fewer) is held in the `review` table for the operator when the model kept it with no earlier context (rule a) or judged it not_accepted (rule b); since HOS-471 a short not_a_promise is dropped like a long one, and a candidate whose thread_key and quote match an OPEN review row is not held again but dropped as `duplicate`. `review --live` prints the open rows worth confirming (rule b not_a_promise rows held before HOS-471 left out), one line per thread and quote with the count it folds, newest first; `live_review()` is the one selection, which `scripts/weekly-review-draft.py` also reads. Plain `review` prints every open row.

An extract run (not --dry-run, not --preview) has a budget of three hours (RUN_BUDGET, HOS-467): each source gets an equal share of what is left when its turn starts, starts no new exchange once its share is spent, and leaves the rest to the next run, which resumes at the oldest unsettled exchange.

Nothing here sends, posts, deletes or marks anything read in any source. The only network calls are the source reads, the local inference queue, which refuses any provider but Lemonade (`QueueRefused`), and, for the meeting source only when COMMITMENTS_MEETING_HOST is set, direct calls to that host.

For the meeting source only, COMMITMENTS_MEETING_HOST (a base URL), COMMITMENTS_MEETING_MODEL (default: slot 1 of the models file) and COMMITMENTS_MEETING_API_KEY send both passes straight to that host instead of the queue; unset, the meeting source uses the queue as every other source does. extract --source meeting --since DATE --preview FILE runs the meeting source over DATE into an in-memory register and writes the result as JSON to FILE; the register is not touched.

Exit codes: 0 the run finished (unanswered and malformed exchanges are counted, not failures); 1 a source read failed, the queue refused, COMMITMENTS_MEETING_API_KEY is missing while COMMITMENTS_MEETING_HOST is set; 2 a bad id or argument, including a COMMITMENTS_MEETING_HOST that does not start with http:// or https:// and a COMMITMENTS_MEETING_API_KEY that contains a character that is not printable ASCII, and slot 1 of the models file `local-models` being empty when a model call needs it; 3 model calls were made and every one returned None, whatever else failed in the run (the unit does not restart on this code: it fails, the failure alert goes out, and the next timer fire tries again; extract --preview exits 1 for it, as before).
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import http.client
import importlib.util
import io
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from dataclasses import dataclass, field
from email.utils import getaddresses
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.utils.api import load_api_key  # noqa: E402
from scripts.utils.data_path import data_path, data_write_dir  # noqa: E402
from scripts.utils.operator_identity import get_operator  # noqa: E402
from scripts.utils.workspace import get_default_tz  # noqa: E402

# ============================================================
# Configuration
# ============================================================

# The model is slot 1 of the models file (`local-models`, HOS-485), read at
# every use. There is no fallback model (HOS-491): an empty slot or a missing
# file gives "", and the entry point about to call the model stops with exit 2.
MODEL_SLOT = 1


def current_model() -> str:
    """Slot 1 of the models file, or "" when it names no model."""
    from scripts.utils import local_models
    return local_models.model(MODEL_SLOT) or ""


def empty_slot_line(script: str, slot: int = MODEL_SLOT) -> str:
    """The one stderr line an entry point prints before it returns 2."""
    return f"{script}: slot {slot} of the models file `local-models` is empty; fill it"


def __getattr__(name: str):
    # `commitments.MODEL` resolves slot 1 at the moment it is read, never at import.
    if name == "MODEL":
        return current_model()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _meeting_model_overridden() -> bool:
    """True when `submit_for("meeting")` takes its model from COMMITMENTS_MEETING_MODEL,
    which needs COMMITMENTS_MEETING_HOST set too; then slot 1 is not used."""
    return bool(load_api_key("COMMITMENTS_MEETING_HOST", required=False).strip()
                and load_api_key("COMMITMENTS_MEETING_MODEL", required=False).strip())


def _slot1_empty(sources) -> bool:
    """True when a model call of these sources would have no model, after printing
    the slot-1 line. The meeting source with its own model set does not need slot 1."""
    if all(s == "meeting" for s in sources) and _meeting_model_overridden():
        return False
    if current_model():
        return False
    print(empty_slot_line("commitments"), file=sys.stderr)
    return True


WIDE_PROMPT = ROOT / "scripts" / "prompts" / "commitments-wide.txt"
CONFIRM_PROMPT = ROOT / "scripts" / "prompts" / "commitments-confirm.txt"
DB_FILE = "commitments.db"
SOURCES = ("mail", "telegram", "mattermost", "meeting")
# 2026-12-02, HOS-470: meeting transcription is switched off; a plain extract skips `meeting`, --source meeting still runs it.
DEFAULT_SOURCES = ("mail", "telegram", "mattermost")

WIDE_MAX_TOKENS = 1024
CONFIRM_MAX_TOKENS = 2048
QUEUE_TIMEOUT_S = 600
RUN_DEADLINE = timedelta(hours=6)
RUN_BUDGET = timedelta(hours=3)  # HOS-467: the 2026-11-30 run took about 32 hours
TEXT_CAP = 6000
CONTEXT_MESSAGES = 6
CONTEXT_WINDOW = timedelta(hours=72)
RECHECK_WINDOW = timedelta(days=7)
FIRST_RUN_WINDOW = timedelta(hours=24)
MAX_ATTEMPTS = 3
SHORT_QUOTE_WORDS = 3

MAIL_FILES = ("inbox-latest.md", "sent-latest.md", "inbox-unread.md")
# HOS-453: an Exchange meeting response is a mail whose subject starts with one of
# these words ("Accepted:", "Declined:", "Tentative:"; the cached body of a plain
# response reads "(No body)"). Only "Accepted" writes an entry by rule.
CALENDAR_ANSWER = re.compile(r"^(Accepted|Declined|Tentative):\s*(.+)$", re.I)
CALENDAR_LOOKAHEAD = timedelta(days=60)  # how far after the answer the meeting date is looked up
TELEGRAM_CLIENT = ROOT / ".claude" / "skills" / "telegram" / "scripts" / "telegram_client.py"
MATTERMOST_CLIENT = ROOT / ".claude" / "skills" / "mattermost" / "scripts" / "mattermost_client.py"
TG_DIALOG_LIMIT = 200
TG_READ_LIMIT = 200       # first page; doubled until the floor is reached
TG_READ_CEILING = 1600    # most messages read from one Telegram chat in one run
MM_READ_LIMIT = 200       # Mattermost's largest page
MM_PAGE_CEILING = 8       # most pages read from one Mattermost channel in one run

DROP_REASONS = ("none", "done_later", "not_accepted", "not_a_promise", "duplicate")
ENTRY_ID = re.compile(r"^C-\d{6}$")
REVIEW_ID = re.compile(r"^R-\d{6}$")
DUE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# The CONFIRM schema, copied from the bench runner (run3.py SCHEMAS["verdict"]).
ITEM = {"type": "object", "additionalProperties": False,
        "required": ["owner", "counterpart", "what", "due", "direction"],
        "properties": {"owner": {"type": "string"}, "counterpart": {"type": "string"},
                       "what": {"type": "string"},
                       "due": {"anyOf": [{"type": "string", "pattern": "^[0-9]{4}-[0-9]{2}-[0-9]{2}$"},
                                         {"type": "null"}]},
                       "direction": {"type": "string", "enum": ["mine", "theirs"]}}}
VITEM = {**ITEM, "required": ["keep", "drop_reason"] + ITEM["required"],
         "properties": {"keep": {"type": "boolean"},
                        "drop_reason": {"type": "string", "enum": list(DROP_REASONS)},
                        **ITEM["properties"]}}
VERDICT_SCHEMA = {"type": "json_schema",
                  "json_schema": {"name": "verdicts", "strict": True,
                                  "schema": {"type": "array", "items": VITEM}}}


class SourceError(RuntimeError):
    """A source could not be read."""


class BadArgument(ValueError):
    """An id or argument refused with exit 2."""


# ============================================================
# Exchanges
# ============================================================

@dataclass
class Message:
    key: str
    thread_key: str
    at: datetime            # aware
    line: str               # the rendered line, chat sources only


@dataclass
class Exchange:
    source: str
    message_key: str
    thread_key: str
    at: datetime
    text: str
    has_earlier: bool
    context_keys: list[str] = field(default_factory=list)
    over_cap: bool = False  # the new message alone is longer than TEXT_CAP and was kept whole
    # HOS-453: a mail answering a meeting invitation with "Accepted", else None:
    # {"meeting", "owner", "counterparty", "direction", "due", "has_body"}
    acceptance: dict | None = None


def should_process(exchange: Exchange) -> bool:
    """The sieve seam (HOS-451): False skips the WIDE call.

    It never raises. Only mode `skip` can return False, for an unflagged exchange
    outside the audit sample; mode `off` (nothing configured) and `shadow` return
    True for every exchange. An error inside the sieve passes with fail_open
    parse_error, and a decision that cannot be logged passes too: an unlogged skip
    is not allowed (scripts/utils/commitments_sieve.py).
    """
    if exchange.source == "meeting":
        # HOS-441: the sieve knows mail, Telegram and Mattermost only; a transcript
        # chunk would go through its chat parser, so it is always processed
        return True
    from scripts.utils import commitments_sieve as sieve

    try:
        state = sieve.current()
    except Exception as exc:  # noqa: BLE001 - a broken sieve configuration never stops a run
        print(f"commitments: sieve configuration unreadable, processing: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return True
    if state.mode == "off":
        return True
    try:
        decision = sieve.decide(sieve.from_s2(exchange), state)
    except Exception as exc:  # noqa: BLE001 - spec section 8: an error inside decide passes
        print(f"commitments: sieve error on {exchange.message_key}, processing: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        decision = sieve.fail_open_decision(exchange.message_key, exchange.source, state.mode,
                                            "parse_error", state.lexicon)
    try:
        sieve.append_record(decision, "extract", get_default_tz())
    except Exception as exc:  # noqa: BLE001 - OSError, or a write guard's refusal: an unlogged skip is not allowed
        print(f"commitments: sieve decision not logged, processing: {type(exc).__name__}: {exc}", file=sys.stderr)
        return True
    return decision.process


def _fit(head: list[str], context: list[str], tail: list[str], oldest_first: bool) -> tuple[str, bool, int]:
    """Decision 5: the WHOLE submitted text is `head`, `context`, `tail` joined by
    newlines, and it is measured against TEXT_CAP as one. Whole context lines are
    dropped from their OLDEST end until it fits; `head` and `tail` are never dropped
    (the channel header and the new message for chat, the new mail for mail), so the
    text may stand over the cap with no context left. Chat context reads oldest first
    (`oldest_first`); mail quoted history reads newest first, its oldest line last.
    Returns the text, whether it is over the cap, and how many context lines it kept:
    the newest ones, so the LAST n of chat context and the FIRST n of mail history."""
    context = list(context)
    while True:
        text = "\n".join([*head, *context, *tail])
        if len(text) <= TEXT_CAP or not context:
            return text, len(text) > TEXT_CAP, len(context)
        context.pop(0 if oldest_first else -1)


def _chat_exchanges(source: str, header_of: dict[str, str], messages: list[Message],
                    wanted: set[str], context_of=None) -> list[Exchange]:
    """One exchange per wanted message, with up to six earlier messages of its thread from 72 h."""
    by_thread: dict[str, list[Message]] = {}
    for m in sorted(messages, key=lambda m: m.at):
        by_thread.setdefault(m.thread_key, []).append(m)
    out = []
    for thread_key, msgs in by_thread.items():
        for i, m in enumerate(msgs):
            if m.key not in wanted:
                continue
            earlier = context_of(m) if context_of else msgs[:i]
            earlier = [e for e in earlier
                       if e.key != m.key and m.at - CONTEXT_WINDOW <= e.at <= m.at][-CONTEXT_MESSAGES:]
            text, over, kept = _fit([header_of[m.key]], [e.line for e in earlier], [m.line], oldest_first=True)
            earlier = earlier[len(earlier) - kept:]  # the flag and the keys name only what was sent
            out.append(Exchange(source, m.key, thread_key, m.at, text, bool(earlier),
                                [e.key for e in earlier], over))
    return out


# ============================================================
# Mail: the Exchange cache, parsed as the bench did (build_set2.py)
# ============================================================

def _boiler(operator: str, company_short: str) -> re.Pattern:
    """Signature and disclaimer lines left out of a mail, as the bench left them out.

    The bench pattern carried the operator's own name and company literally;
    here they come from `get_operator()`. The bench's lines naming one
    third-party firm's address are not carried into the engine.
    """
    parts = [r"CONFIDENTIALITY NOTICE", r"This email and any attachments", r"We enforce strict security",
             r"Mobile / WhatsApp", r"Telegram: @", r"\[cid:", r"^\s*\[X\]\s*$", r"Chief Executive Officer",
             r"P Please consider", r"^\s*\[\d{10,}\]\s*$", r"^\s*---\s*$", r"^\s*T:\s+\+"]
    if operator:
        parts.append(r"^\s*" + re.escape(operator) + r"\s*$")
    if company_short:
        parts.append(r"^\s*\[" + re.escape(company_short) + r"\]")
    return re.compile("(" + "|".join(parts) + ")")


SECRET = [(re.compile(r"pwd=[A-Za-z0-9._-]+"), "pwd=[BLANKED]"),
          (re.compile(r"odk_[A-Za-z0-9]+"), "[BLANKED-KEY]"),
          (re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b"), "[BLANKED-IBAN]")]
QUOTED_START = re.compile(r"^(From|Sent):\s|^On .+ wrote:\s*$|^-{2,}\s*Original Message", re.I)
QUOTED_HEADER = re.compile(r"^(From|Sent|To|Cc|Date|Subject):\s|^On .+ wrote:\s*$|^-{2,}\s*Original Message", re.I)


def blank(s: str) -> str:
    for rx, rep in SECRET:
        s = rx.sub(rep, s)
    return s


# A section header as scripts/sync-exchange.py writes it: "## <number>. <subject>",
# then an empty line, then the "**From:** " line that it writes for every mail
# (read in sync_emails, 2026-12-08).
MAIL_HEADER = re.compile(r"## ([0-9]+)\. (.*)")


def mail_sections(text: str) -> dict[str, list[str]]:
    """The cache file cut into mails: number -> its lines, the first one "Subject: ...".

    A line opens a new mail only when it has the writer's header shape AND the
    first empty line after it is directly followed by a "**From:** " line. Every
    other line that starts with "## " is text of the mail it stands in (HOS-531:
    a mail body with a markdown heading used to stop the run with IndexError,
    cut the mail at the heading, or replace another mail). Known limit: a body
    that itself holds a header-shaped line with a "**From:** " line after its
    next empty line is still read as a new mail, and a real header that fails
    the test (a subject that holds an empty line) joins the mail before it
    without a message.
    """
    lines = text.splitlines()
    out: dict[str, list[str]] = {}
    cur = None
    for i, line in enumerate(lines):
        m = MAIL_HEADER.fullmatch(line)
        if m:
            j = i + 1
            while j < len(lines) and lines[j] != "":
                j += 1
            if j + 1 < len(lines) and lines[j + 1].startswith("**From:** "):
                cur = m.group(1)
                out[cur] = ["Subject: " + m.group(2)]
                continue
        if cur:
            out[cur].append(line)
    return out


def mail_clean(raw_lines: list[str], boiler: re.Pattern) -> str:
    lines = []
    for ln in raw_lines:
        if not ln.strip() or boiler.search(ln):
            continue
        ln = ln.replace("**", "")
        if ln.startswith("Status:"):
            continue
        lines.append(ln.rstrip())
    return "\n".join(lines)


def norm_subject(s: str) -> str:
    s = s.lower()
    s = re.sub(r"^(subject:\s*)", "", s)
    while True:
        t = re.sub(r"^\s*(re|fw|fwd|accepted|declined|tentative|canceled|\[external\]re)\s*:\s*", "", s)
        if t == s:
            return s.strip()
        s = t


def mail_meta(raw_lines: list[str]) -> dict[str, str]:
    meta = {}
    for ln in raw_lines[:8]:
        m = re.match(r"\*\*(From|Date|To|CC):\*\*\s*(.*)", ln)
        if m:
            meta[m.group(1)] = m.group(2).strip()
    return meta


def mail_key(fname: str, num: str, raw_lines: list[str]) -> str:
    """The cache keeps no Message-ID, and its section number shifts with every sync.

    So the key is the file name and the first 16 hex of sha256 over "Date|From|Subject"
    of the section header, stable while the mail stays in the file (HOS-440, HELM's
    answer FIX to decision 14). `num` is unused and kept for the call site.
    """
    meta = mail_meta(raw_lines)
    subject = raw_lines[0][len("Subject: "):] if raw_lines else ""
    digest = hashlib.sha256(f"{meta.get('Date', '')}|{meta.get('From', '')}|{subject}".encode("utf-8"))
    return f"mail:{fname}#{digest.hexdigest()[:16]}"


def mail_body_digest(raw_lines: list[str]) -> str:
    """sha256 of a section's lines without the Subject line and the bold header fields,
    so a header field one cache file has and another lacks does not change it (HOS-566)."""
    body = "\n".join(ln for ln in raw_lines[1:] if not re.match(r"\*\*[^*]+:\*\*", ln))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _addr(field: str) -> tuple[str, str]:
    """("Name", "mail@host") of the FIRST recipient in a header field, "" where absent.

    The field is split into recipients first (a comma outside quotes and angle
    brackets, by the standard library), so a list never runs into its second
    recipient (HOS-453 review round 1). A field with no "@" is a bare name and
    has no address: getaddresses("A B") answers ("", "A"), MEASURED 2026-11-29.
    """
    if "@" not in (field or ""):
        return (field or "").split(",")[0].strip(), ""
    found = [(n.strip(), a.strip()) for n, a in getaddresses([field or ""]) if n.strip() or a.strip()]
    return found[0] if found else ("", "")


def _calendar_index(tz) -> dict[str, list[date]]:
    """Every meeting subject in the calendar cache, normalised, with its sorted dates.

    The day files are `YYYY-MM-DD.md` under the registry name `exchange-calendar-cache`,
    one table row per meeting, `| HH:MM | Subject | Location |` (read 2026-11-29 in
    `scripts/sync-exchange.py` output). An unreadable cache gives an empty index and
    a stderr line: the entry is then written with no due date, never skipped.
    """
    index: dict[str, list[date]] = {}
    try:
        cal = data_path("exchange-calendar-cache")
    except Exception as exc:  # DataPathError and its kin: the cache cannot be named
        print(f"commitments: calendar cache not readable ({exc}); acceptances get no due date",
              file=sys.stderr)
        return index
    if not cal.is_dir():
        print(f"commitments: no calendar cache at {cal}; acceptances get no due date", file=sys.stderr)
        return index
    for f in sorted(cal.glob("????-??-??.md")):
        try:
            day = date.fromisoformat(f.stem)
            text = f.read_text(encoding="utf-8")
        except (ValueError, OSError, UnicodeDecodeError) as exc:
            print(f"commitments: calendar {f.name} skipped: {exc}", file=sys.stderr)
            continue
        for ln in text.splitlines():
            cells = [c.strip() for c in ln.strip().strip("|").split("|")]
            if len(cells) >= 2 and re.fullmatch(r"\d{1,2}:\d{2}", cells[0]):
                index.setdefault(norm_what(cells[1]), []).append(day)
    for days in index.values():
        days.sort()
    return index


def mail_acceptance(raw_lines: list[str], at: datetime, who: dict, calendar) -> dict | None:
    """HOS-453: the register entry a calendar acceptance implies, or None.

    The accepting party is the sender and the organiser is the first recipient: an
    Exchange meeting response goes from the invitee to the organiser. The meeting
    date is the first date in the calendar cache, on or after the day of the answer
    and within CALENDAR_LOOKAHEAD, whose meeting carries the same subject; a
    recurring series therefore gets its next occurrence. None found: due stays null.
    `calendar` is a callable returning the index, so the cache is read only when a
    mail of the run is an acceptance.
    """
    m = CALENDAR_ANSWER.match(raw_lines[0][len("Subject: "):].strip() if raw_lines else "")
    if not m or m.group(1).lower() != "accepted":
        return None
    meeting = m.group(2).strip()
    meta = mail_meta(raw_lines)
    owner, owner_mail = _addr(meta.get("From", ""))
    organiser, organiser_mail = _addr(meta.get("To", ""))
    me_name = norm_what(who.get("name") or "")
    # by address when both sides have one; the name decides only when an address is
    # missing (HOS-453 review round 1). The operator's addresses are the identity's
    # `email` and the mailbox the cache mirrors, EXCHANGE_EMAIL, which
    # scripts/sync-exchange.py treats as the operator's own; the identity email can be
    # another mailbox than the one whose Sent folder the cache holds.
    me_mails = {a for a in ((who.get("email") or "").strip().lower(),
                            load_api_key("EXCHANGE_EMAIL", required=False).strip().lower()) if a}
    mine = (owner_mail.lower() in me_mails if me_mails and owner_mail
            else bool(me_name and norm_what(owner) == me_name))
    first = at.date()
    due = next((d for d in calendar().get(norm_what(meeting), [])
                if first <= d <= first + CALENDAR_LOOKAHEAD), None)
    # anything but the header lines, the status line, the separator and "(No body)"
    has_body = any(ln.strip() and not re.match(r"\*\*(From|Date|To|CC|Status):\*\*", ln)
                   and ln.strip() not in ("---", "(No body)") for ln in raw_lines[1:])
    return {"meeting": meeting, "owner": owner or owner_mail, "counterparty": organiser or organiser_mail,
            "direction": "mine" if mine else "theirs", "due": due.isoformat() if due else None,
            "has_body": has_body}


def read_mail(floor: datetime, tz) -> list[tuple[Exchange, datetime]]:
    """Every cached mail dated at or after `floor`, one exchange each."""
    try:
        cache = data_path("exchange-email-cache")
    except Exception as exc:  # DataPathError and its kin: the source cannot be named
        raise SourceError(f"mail: exchange-email-cache: {exc}") from exc
    who = get_operator()
    boiler = _boiler(who.get("name") or "", who.get("company_short") or "")
    out: dict[str, Exchange] = {}
    seen_file = False
    cal_index: dict[str, list[date]] | None = None

    def calendar() -> dict[str, list[date]]:
        nonlocal cal_index
        if cal_index is None:
            cal_index = _calendar_index(tz)
        return cal_index
    # HOS-566 S13.N2: (Date|From|Subject, body digest) of the mails taken from EARLIER files
    taken: set[tuple[str, str]] = set()
    for fname in MAIL_FILES:
        path = cache / fname
        if not path.is_file():
            continue
        seen_file = True
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise SourceError(f"mail: {path.name}: {exc}") from exc
        sections = list(mail_sections(text).items())
        keys = [mail_key(fname, num, lines) for num, lines in sections]
        digests = [mail_body_digest(lines) for _num, lines in sections]
        last = {k: i for i, k in enumerate(keys)}
        taken_here: set[tuple[str, str]] = set()
        for i, (num, lines) in enumerate(sections):
            meta = mail_meta(lines)
            same = (f"{meta.get('Date', '')}|{meta.get('From', '')}|{lines[0][len('Subject: '):]}", digests[i])
            if same in taken:
                continue  # S13.N2: the same mail was already taken from an earlier file
            # S13.L6: the LAST section with a key keeps it; an earlier one with another
            # body gets a suffix, one with the same body is the same mail and is skipped
            key = keys[i]
            if last[key] != i:
                if digests[i] == digests[last[key]]:
                    continue
                key = f"{key}-{digests[i][:8]}"
            try:
                # S14.N1: sync-exchange.py writes the Date text in UTC with no zone marker
                at = datetime.strptime(meta.get("Date", ""), "%Y-%m-%d %H:%M").replace(
                    tzinfo=timezone.utc).astimezone(tz)
            except ValueError:
                print(f"commitments: mail {fname}#{num} has no readable Date; skipped", file=sys.stderr)
                continue
            if at < floor:
                continue
            body_lines = blank(mail_clean(lines, boiler)).splitlines()
            # the header block is at most five lines (Subject, From, Date, To, CC); the
            # quoted history starts at its first From:/Sent:/On ... wrote: line after it
            q = next((i for i, ln in enumerate(body_lines) if i >= 5 and QUOTED_START.match(ln)),
                     len(body_lines))
            body, over, kept = _fit(body_lines[:q], body_lines[q:], [], oldest_first=False)
            # earlier context is quoted history that reached the model, not its header lines alone
            history = any(not QUOTED_HEADER.match(ln) for ln in body_lines[q:q + kept])
            out[key] = Exchange("mail", key, "mail:" + norm_subject(lines[0]), at, body, history,
                                over_cap=over, acceptance=mail_acceptance(lines, at, who, calendar))
            taken_here.add(same)
        taken |= taken_here
    if not seen_file:
        raise SourceError(f"mail: none of {', '.join(MAIL_FILES)} in {cache}")
    return [(ex, ex.at) for ex in out.values()]


# ============================================================
# Telegram (read only: dialog list and cmd_read)
# ============================================================

def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise SourceError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # a dataclass in the module looks itself up here
    spec.loader.exec_module(module)
    return module


async def _telegram_messages(floor: datetime, tz) -> tuple[list[Message], dict[str, str], datetime | None]:
    tc = _load_module(TELEGRAM_CLIENT, "commitments_telegram_client")
    if not Path(tc.SESSION_PATH + ".session").is_file():
        # create_client would make a fresh, unauthorised session file here; refuse instead
        raise SourceError(f"telegram: no session file in {Path(tc.SESSION_DIR)}; run the client's setup first")
    client = tc.create_client()
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise SourceError("telegram: the session is not authorised")
        messages: list[Message] = []
        header_of: dict[str, str] = {}
        ceiling_at: datetime | None = None
        async for d in client.iter_dialogs(limit=TG_DIALOG_LIMIT):
            if d.date is None or d.date < floor:
                continue
            if d.is_channel and not d.is_group:
                continue  # broadcast channel
            if d.is_user and (getattr(d.entity, "bot", False) or getattr(d.entity, "is_self", False)):
                continue  # bots and Saved Messages are not conversations with a person
            if not (d.is_user or d.is_group):
                continue
            header = "Telegram direct chat" if d.is_user else "Telegram group chat"
            # cmd_read has no offset, so a deeper read asks again for twice as many,
            # until the oldest message read is older than floor - 72 h or the chat ends
            limit = TG_READ_LIMIT
            while True:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    await tc.cmd_read(client, argparse.Namespace(
                        chat=str(d.id), limit=limit, min_id=None, reverse=False, json=True))
                got = json.loads(buf.getvalue()).get("messages") or []
                dates = [datetime.fromisoformat(m["date"]) for m in got if m.get("date")]
                if len(got) < limit or (dates and min(dates) < floor - CONTEXT_WINDOW):
                    break
                if limit >= TG_READ_CEILING:
                    oldest = min(dates) if dates else floor
                    ceiling_at = oldest if ceiling_at is None else min(ceiling_at, oldest)
                    print(f"commitments: telegram chat {d.id}: {limit} messages read and the floor not "
                          f"reached; the watermark stays at or before {oldest.isoformat()}", file=sys.stderr)
                    break
                limit *= 2
            thread_key = f"tg:{d.id}"
            for m in got:
                if not m.get("text") or not m.get("date"):
                    continue
                at = datetime.fromisoformat(m["date"])
                if at < floor - CONTEXT_WINDOW:
                    continue
                key = f"tg:{d.id}:{m['id']}"
                line = f"[{at.astimezone(tz).strftime('%Y-%m-%d %H:%M')}] {m['sender']}: {m['text']}"
                messages.append(Message(key, thread_key, at, line))
                header_of[key] = header
        return messages, header_of, ceiling_at
    finally:
        await client.disconnect()


def read_telegram(floor: datetime, tz) -> tuple[list[Message], dict[str, str], datetime | None]:
    try:
        return asyncio.run(_telegram_messages(floor, tz))
    except SourceError:
        raise
    except SystemExit as exc:  # the client exits on missing credentials, after printing why
        raise SourceError(f"telegram: the client stopped (exit {exc.code})") from exc
    except Exception as exc:  # telethon raises its own RPC and connection errors
        raise SourceError(f"telegram: {type(exc).__name__}: {exc}") from exc


# ============================================================
# Meeting transcripts (HOS-441; written by scripts/meeting-loop.py)
# ============================================================

MEETING_HEADER_LINES = 3  # Subject:, Event-Start:, Recording:, then a blank line


def _meeting_chunks(lines: list[str]) -> list[str]:
    """The transcript cut at line boundaries into chunks of at most TEXT_CAP characters;
    a single line longer than the cap is cut inside the line."""
    chunks: list[str] = []
    cur: list[str] = []
    size = 0
    for line in lines:
        while len(line) > TEXT_CAP:
            if cur:
                chunks.append("\n".join(cur))
                cur, size = [], 0
            chunks.append(line[:TEXT_CAP])
            line = line[TEXT_CAP:]
        add = len(line) + (1 if cur else 0)
        if cur and size + add > TEXT_CAP:
            chunks.append("\n".join(cur))
            cur, size, add = [], 0, len(line)
        cur.append(line)
        size += add
    if cur and any(s.strip() for s in cur):
        chunks.append("\n".join(cur))
    return chunks


def read_meeting(floor: datetime, tz) -> list[Exchange]:
    """One exchange per transcript chunk of every recording `meeting-loop.py` marked done
    at or after `floor`. Never raises SourceError: a day with no meeting, or a loop that
    has not run yet, is not a failed source (one stderr line, no exchanges)."""
    try:
        state = data_path("runtime:meeting-loop/state") / "processed.jsonl"
        cache = data_path("runtime:meeting-loop/cache")
    except Exception as exc:  # noqa: BLE001 - DataPathError and its kin: the store cannot be named
        print(f"commitments: meeting: runtime:meeting-loop cannot be named: {exc}", file=sys.stderr)
        return []
    if not state.is_file() or not cache.is_dir():
        print(f"commitments: meeting: no {state.name} or no transcript cache yet; nothing to read",
              file=sys.stderr)
        return []
    try:
        raw = state.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        print(f"commitments: meeting: {state.name} unreadable: {exc}", file=sys.stderr)
        return []
    out: dict[str, Exchange] = {}
    for num, line in enumerate(raw, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if row.get("status") != "done":
                continue
            at = datetime.fromisoformat(row["processed_at"])
            stem = Path(row["path"]).stem
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            print(f"commitments: meeting: {state.name} line {num} unreadable, skipped: {type(exc).__name__}",
                  file=sys.stderr)
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=tz)
        if at < floor:
            continue
        try:
            text = (cache / f"{stem}.txt").read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            print(f"commitments: meeting: transcript of line {num} unreadable, skipped: {type(exc).__name__}",
                  file=sys.stderr)
            continue
        body = text.splitlines()[MEETING_HEADER_LINES + 1:]
        subject = norm_what(row.get("subject") or "")
        thread_key = "meeting:" + (subject or "unknown")
        for k, chunk in enumerate(_meeting_chunks(body), 1):
            key = f"meeting:{stem}:{k}"
            out[key] = Exchange("meeting", key, thread_key, at, chunk, False, [], False)
    return list(out.values())


# ============================================================
# Mattermost (read only: me, my_channels, posts, thread, users_by_ids)
# ============================================================

def read_mattermost(floor: datetime, tz) -> tuple[list[Message], dict[str, str], dict[str, list[Message]],
                                                  datetime | None]:
    """Messages, their channel headers, for each thread reply its earlier thread posts, and the
    oldest time read in a channel whose page ceiling stopped the read (None when none did)."""
    mm = _load_module(MATTERMOST_CLIENT, "commitments_mattermost_client")
    url = load_api_key("MATTERMOST_URL", required=False)
    token = load_api_key("MATTERMOST_TOKEN", required=False)
    if not url or not token:
        raise SourceError("mattermost: MATTERMOST_URL and MATTERMOST_TOKEN must be set in .env")
    operator = get_operator().get("name") or "Operator"
    try:
        cl = mm.Client(url, token)
        me = cl.me()["id"]
        floor_ms = int((floor - CONTEXT_WINDOW).timestamp() * 1000)

        def name_of(user_id: str) -> str:
            if user_id == me:
                return operator
            u = cl.users_by_ids([user_id]).get(user_id) or {}
            full = " ".join(p for p in (u.get("first_name"), u.get("last_name")) if p)
            return full or u.get("username") or user_id

        def to_message(c: dict, p: dict) -> Message:
            at = datetime.fromtimestamp(p["create_at"] / 1000, tz=timezone.utc)
            root = p.get("root_id") or ""
            thread_key = f"mm:{c['id']}" + (f":{root}" if root else "")
            line = (f"[{at.astimezone(tz).strftime('%Y-%m-%d %H:%M')}] "
                    f"{name_of(p.get('user_id', ''))}: {(p.get('message') or '').strip()}")
            return Message(f"mm:{p['id']}", thread_key, at, line)

        messages: list[Message] = []
        header_of: dict[str, str] = {}
        thread_context: dict[str, list[Message]] = {}
        ceiling_at: datetime | None = None
        for c in cl.my_channels():
            if int(c.get("last_post_at") or 0) < int(floor.timestamp() * 1000):
                continue
            header = "Mattermost direct message" if c.get("type") == "D" else "Mattermost channel"
            # page back (newest first) until a post older than floor - 72 h or the channel ends;
            # page 0 is Client.posts itself, later pages the same GET with `page`
            raw = cl.posts(c["id"], MM_READ_LIMIT)
            page = 0
            while (len(raw) == (page + 1) * MM_READ_LIMIT
                   and min(int(p.get("create_at") or 0) for p in raw) >= floor_ms):
                if page + 1 >= MM_PAGE_CEILING:
                    oldest = datetime.fromtimestamp(min(int(p.get("create_at") or 0) for p in raw) / 1000,
                                                    tz=timezone.utc)
                    ceiling_at = oldest if ceiling_at is None else min(ceiling_at, oldest)
                    print(f"commitments: mattermost channel {c['id']}: {len(raw)} posts read and the floor "
                          f"not reached; the watermark stays at or before {oldest.isoformat()}", file=sys.stderr)
                    break
                page += 1
                raw += mm.ordered(cl.call("GET", f"/channels/{c['id']}/posts",
                                          query={"per_page": MM_READ_LIMIT, "page": page}))
            posts = [p for p in reversed(raw)
                     if (p.get("message") or "").strip() and int(p.get("create_at") or 0) >= floor_ms]
            cl.users_by_ids(p.get("user_id") for p in posts)
            for p in posts:
                m = to_message(c, p)
                messages.append(m)
                header_of[m.key] = header
                root = p.get("root_id")
                if root and m.at >= floor:
                    earlier = [to_message(c, q) for q in cl.thread(root)
                               if (q.get("message") or "").strip() and q["id"] != p["id"]]
                    # the root itself sits in the thread too; keep it, in thread order
                    for e in earlier:
                        if e.key == f"mm:{root}":
                            e.thread_key = m.thread_key
                    thread_context[m.key] = [e for e in earlier if e.at <= m.at]
        return messages, header_of, thread_context, ceiling_at
    except mm.MMError as exc:
        raise SourceError(f"mattermost: {exc}") from exc
    except (OSError, ValueError, KeyError) as exc:
        raise SourceError(f"mattermost: {type(exc).__name__}: {exc}") from exc


# ============================================================
# Store
# ============================================================

_SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id TEXT PRIMARY KEY, direction TEXT, owner TEXT, counterparty TEXT, what TEXT,
    due TEXT, status TEXT NOT NULL CHECK (status IN ('open','done')), source TEXT,
    thread_key TEXT, source_links TEXT NOT NULL, evidence_link TEXT,
    first_seen TEXT NOT NULL, updated TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS drops (
    id INTEGER PRIMARY KEY AUTOINCREMENT, thread_key TEXT, message_key TEXT,
    candidate TEXT NOT NULL, reason TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS review (
    id TEXT PRIMARY KEY, candidate TEXT NOT NULL, rule TEXT NOT NULL CHECK (rule IN ('a','b')),
    message_key TEXT, state TEXT NOT NULL CHECK (state IN ('open','kept','dropped')), at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS processed (
    message_key TEXT PRIMARY KEY, state TEXT NOT NULL CHECK (state IN ('done','malformed','retry')),
    attempts INTEGER NOT NULL DEFAULT 0, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, watermark TEXT NOT NULL, at TEXT NOT NULL);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def db_path() -> Path:
    return data_path("commitments") / DB_FILE


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(data_write_dir("commitments") / DB_FILE, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(_SCHEMA)
    return conn


def connect_readonly() -> sqlite3.Connection | None:
    path = db_path()
    if not path.is_file():
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _next_id(conn, table: str, prefix: str) -> str:
    sql = {"entries": "SELECT MAX(CAST(SUBSTR(id, 3) AS INTEGER)) FROM entries",
           "review": "SELECT MAX(CAST(SUBSTR(id, 3) AS INTEGER)) FROM review"}[table]
    row = conn.execute(sql).fetchone()
    return f"{prefix}-{(row[0] or 0) + 1:06d}"


def norm_what(s: str) -> str:
    return " ".join((s or "").lower().split())


def _match(conn, thread_key: str, owner: str, counterparty: str, what: str, open_only: bool = False):
    rows = conn.execute("SELECT * FROM entries WHERE thread_key=? AND owner=? AND counterparty=?",
                        (thread_key, owner, counterparty)).fetchall()
    if open_only:
        rows = [r for r in rows if r["status"] == "open"]
    want = norm_what(what)
    return next((r for r in rows if norm_what(r["what"]) == want), None)


def _clean_due(due) -> str | None:
    if isinstance(due, str) and DUE_RE.match(due):
        try:
            date.fromisoformat(due)
            return due
        except ValueError:
            return None
    return None


def upsert_entry(conn, source: str, thread_key: str, message_key: str,
                 verdict: dict, *, open_only: bool = False) -> str:
    """Decision 6: same thread, owner, counterparty and normalised `what` updates; else a new row.

    `_apply` and the review keep path pass `open_only=True`, so a new promise matching a done entry
    opens a new one (HOS-566 S13.N1); `calendar_rule` keeps the HOS-453 repeat-acceptance update."""
    owner = str(verdict.get("owner") or "")
    counterparty = str(verdict.get("counterpart") or "")
    what = str(verdict.get("what") or "")
    due = _clean_due(verdict.get("due"))
    hit = _match(conn, thread_key, owner, counterparty, what, open_only=open_only)
    if hit is not None:
        links = json.loads(hit["source_links"])
        if message_key not in links:
            links.append(message_key)
        # decision 6, HELM ruling 2026-11-28: null is not a different due; a later
        # exchange that states no date leaves the stated deadline in place
        new_due = due if due is not None else hit["due"]
        conn.execute("UPDATE entries SET due=?, source_links=?, updated=? WHERE id=?",
                     (new_due, json.dumps(links), now_iso(), hit["id"]))
        return "updated"
    direction = verdict.get("direction") if verdict.get("direction") in ("mine", "theirs") else "theirs"
    conn.execute(
        "INSERT INTO entries (id, direction, owner, counterparty, what, due, status, source, thread_key,"
        " source_links, evidence_link, first_seen, updated) VALUES (?,?,?,?,?,?,'open',?,?,?,NULL,?,?)",
        (_next_id(conn, "entries", "C"), direction, owner, counterparty, what, due, source, thread_key,
         json.dumps([message_key]), now_iso(), now_iso()))
    return "new"


def add_drop(conn, thread_key: str, message_key: str, candidate: dict, reason: str) -> None:
    conn.execute("INSERT INTO drops (thread_key, message_key, candidate, reason, at) VALUES (?,?,?,?,?)",
                 (thread_key, message_key, json.dumps(candidate, ensure_ascii=False), reason, now_iso()))


def add_review(conn, candidate: dict, rule: str, message_key: str) -> None:
    conn.execute("INSERT INTO review (id, candidate, rule, message_key, state, at) VALUES (?,?,?,?,'open',?)",
                 (_next_id(conn, "review", "R"), json.dumps(candidate, ensure_ascii=False), rule,
                  message_key, now_iso()))


def held_already(conn, record: dict) -> bool:
    """HOS-471: an OPEN review row with the same thread_key and the same wide quote exists."""
    row = conn.execute(
        "SELECT 1 FROM review WHERE state='open' AND json_extract(candidate, '$.thread_key')=?"
        " AND json_extract(candidate, '$.wide.quote')=? LIMIT 1",
        (record.get("thread_key"), (record.get("wide") or {}).get("quote"))).fetchone()
    return row is not None


def live_review(conn) -> list[dict]:
    """HOS-471: the open review rows the operator should confirm, newest first.

    Every open row except rule b with drop_reason not_a_promise (held before HOS-471),
    folded to one item per (thread_key, wide quote); the item shows the newest row of
    its group and `count`, how many rows it folds. Read only.
    """
    rows = conn.execute("SELECT * FROM review WHERE state='open' ORDER BY id DESC").fetchall()
    out: dict[tuple, dict] = {}
    for r in rows:
        c = json.loads(r["candidate"])
        v, w = c.get("verdict") or {}, c.get("wide") or {}
        if r["rule"] == "b" and v.get("drop_reason") == "not_a_promise":
            continue
        key = (c.get("thread_key"), w.get("quote"))
        if key in out:
            out[key]["count"] += 1
            continue
        out[key] = {"id": r["id"], "rule": r["rule"], "owner": v.get("owner"), "counterpart": v.get("counterpart"),
                    "what": v.get("what"), "quote": w.get("quote"), "reason": v.get("drop_reason"),
                    "message_key": r["message_key"], "at": r["at"], "count": 1}
    return list(out.values())


def live_review_line(item: dict) -> str:
    folded = f"  (x{item['count']})" if item["count"] > 1 else ""
    return (f"{item['id']}  rule {item['rule']}  {item['owner']} -> {item['counterpart']}: {item['what']}"
            f"  quote {item['quote']!r}{folded}")


def mark_processed(conn, message_key: str, state: str) -> int:
    """Record the outcome; a retry adds one attempt and returns the new count."""
    row = conn.execute("SELECT attempts FROM processed WHERE message_key=?", (message_key,)).fetchone()
    attempts = (row["attempts"] if row else 0) + (1 if state != "done" else 0)
    if state == "retry" and attempts >= MAX_ATTEMPTS:
        state = "malformed"
    conn.execute("INSERT INTO processed (message_key, state, attempts, at) VALUES (?,?,?,?) "
                 "ON CONFLICT(message_key) DO UPDATE SET state=excluded.state, attempts=excluded.attempts,"
                 " at=excluded.at", (message_key, state, attempts, now_iso()))
    return attempts if state != "malformed" else MAX_ATTEMPTS


# ============================================================
# Model calls
# ============================================================

def lenient(content: str):
    """The bench's parser: strip think tags and code fences, take the outermost [ ... ]."""
    s = re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", s, flags=re.S)
    if m:
        s = m.group(1).strip()
    if not s.startswith("["):
        a, b = s.find("["), s.rfind("]")
        if a != -1 and b > a:
            s = s[a:b + 1]
    return json.loads(s)


def fill(template: str, exchange: Exchange, candidates: list | None = None) -> str:
    who = get_operator()
    out = (template.replace("{operator}", who.get("name") or "Operator")
           .replace("{company}", who.get("company") or "the operator's company")
           .replace("{today}", exchange.at.astimezone(get_default_tz()).date().isoformat())
           .replace("{context}", ""))
    if candidates is not None:
        out = out.replace("{candidates}", json.dumps(candidates, ensure_ascii=False, indent=1))
    return out.replace("{text}", exchange.text)  # last, so text cannot carry a placeholder in


def _body(prompt: str, max_tokens: int, schema: dict | None) -> dict:
    from scripts.utils import local_models
    # Slot 1's thinking switch; absent keeps thinking off, as always. With thinking on,
    # the helper adds the fixed low reasoning effort (HOS-559).
    body = {"messages": [{"role": "user", "content": prompt}], "temperature": 0, "stream": False,
            **local_models.request_fields(MODEL_SLOT, unset=False), "max_tokens": max_tokens}
    if schema is not None:
        body["response_format"] = schema
    return body


def _content(answer: dict) -> str | None:
    try:
        return answer["choices"][0]["message"].get("content") or ""
    except (KeyError, IndexError, TypeError, AttributeError):
        return None


def words(quote) -> int:
    """Decision 10: whitespace-separated tokens after REMOVING punctuation, so "I'll" and
    "follow-up" are one word each."""
    return len(re.sub(r"[^\w\s]", "", str(quote or "")).split())


@dataclass
class Tally:
    exchanges: int = 0
    done: int = 0
    unanswered: int = 0
    malformed_retry: int = 0
    malformed_final: int = 0
    new: int = 0
    updated: int = 0
    closed: int = 0
    drops: int = 0
    reviews: int = 0
    calls: int = 0
    answered: int = 0
    calendar: int = 0  # acceptances written by the HOS-453 rule, no model call


def process(conn, ex: Exchange, deadline: str, tally: Tally, submit, model: str | None = None) -> None:
    """One exchange: WIDE, then CONFIRM, then the register. Raises QueueRefused."""
    model = model or current_model()
    tally.exchanges += 1
    if ex.acceptance is not None and calendar_rule(conn, ex, tally):
        return
    if not should_process(ex):
        mark_processed(conn, ex.message_key, "done")
        tally.done += 1
        return
    tally.calls += 1
    answer = submit(model, _body(fill(WIDE_PROMPT.read_text(encoding="utf-8"), ex), WIDE_MAX_TOKENS, None),
                    deadline, QUEUE_TIMEOUT_S)
    if answer is None:
        _failed(conn, ex, None, tally, unanswered=True)
        return
    tally.answered += 1
    wide = None
    content = _content(answer)
    if content is not None:
        try:
            wide = lenient(content)
        except ValueError:
            wide = None
    if not isinstance(wide, list) or not all(isinstance(c, dict) for c in wide):
        _failed(conn, ex, None, tally)
        return
    if not wide:
        mark_processed(conn, ex.message_key, "done")
        tally.done += 1
        return
    tally.calls += 1
    answer = submit(model, _body(fill(CONFIRM_PROMPT.read_text(encoding="utf-8"), ex, wide),
                                 CONFIRM_MAX_TOKENS, VERDICT_SCHEMA), deadline, QUEUE_TIMEOUT_S)
    if answer is None:
        _failed(conn, ex, wide, tally, unanswered=True)
        return
    tally.answered += 1
    verdicts = None
    content = _content(answer)
    if content is not None:
        try:
            verdicts = json.loads(content.strip())
        except ValueError:
            verdicts = None
    if (not isinstance(verdicts, list) or len(verdicts) != len(wide)
            or not all(isinstance(v, dict) for v in verdicts)):
        _failed(conn, ex, wide, tally)
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        for cand, v in zip(wide, verdicts, strict=True):
            _apply(conn, ex, cand, v, tally)
        mark_processed(conn, ex.message_key, "done")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    tally.done += 1


def calendar_rule(conn, ex: Exchange, tally: Tally) -> bool:
    """HOS-453 (sieve spec section 9 item 8, approved 2026-11-28): an acceptance is
    written by rule, through the decision 6 match, so a repeat updates the entry.

    True: the exchange is settled and marked processed with no model call. False
    when the acceptance carries a text of its own: the entry is still written, and
    the mail then takes the normal path, because that text may hold another promise.
    """
    a = ex.acceptance
    verdict = {"owner": a["owner"], "counterpart": a["counterparty"], "direction": a["direction"],
               "what": f"attend the meeting: {a['meeting']}", "due": a["due"]}
    conn.execute("BEGIN IMMEDIATE")
    try:
        outcome = upsert_entry(conn, ex.source, ex.thread_key, ex.message_key, verdict)
        if not a["has_body"]:
            mark_processed(conn, ex.message_key, "done")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    tally.calendar += 1
    tally.new += outcome == "new"
    tally.updated += outcome == "updated"
    if a["has_body"]:
        return False
    tally.done += 1
    return True


def _apply(conn, ex: Exchange, cand: dict, v: dict, tally: Tally) -> None:
    keep = v.get("keep") is True
    reason = v.get("drop_reason") if v.get("drop_reason") in DROP_REASONS else "none"
    short = words(cand.get("quote")) <= SHORT_QUOTE_WORDS
    record = {"wide": cand, "verdict": v, "source": ex.source, "thread_key": ex.thread_key}
    if short and keep and not ex.has_earlier and held_already(conn, record):
        add_drop(conn, ex.thread_key, ex.message_key, record, "duplicate")
        tally.drops += 1
    elif short and keep and not ex.has_earlier:
        add_review(conn, record, "a", ex.message_key)
        tally.reviews += 1
    elif short and not keep and reason == "not_accepted" and held_already(conn, record):
        add_drop(conn, ex.thread_key, ex.message_key, record, "duplicate")
        tally.drops += 1
    elif short and not keep and reason == "not_accepted":
        # HOS-471: a short quote judged not_a_promise ("ok", "Yes") is dropped like a long one
        add_review(conn, record, "b", ex.message_key)
        tally.reviews += 1
    elif keep:
        outcome = upsert_entry(conn, ex.source, ex.thread_key, ex.message_key, v, open_only=True)
        tally.new += outcome == "new"
        tally.updated += outcome == "updated"
    elif reason == "done_later":
        hit = _match(conn, ex.thread_key, str(v.get("owner") or ""), str(v.get("counterpart") or ""),
                     str(v.get("what") or ""), open_only=True)
        if hit is not None:
            conn.execute("UPDATE entries SET status='done', evidence_link=?, updated=? WHERE id=?",
                         (ex.message_key, now_iso(), hit["id"]))
            tally.closed += 1
        else:
            add_drop(conn, ex.thread_key, ex.message_key, record, "done_later")
            tally.drops += 1
    else:
        add_drop(conn, ex.thread_key, ex.message_key, record, reason)
        tally.drops += 1


def _failed(conn, ex: Exchange, wide: list | None, tally: Tally, unanswered: bool = False) -> None:
    """An exchange that gave no usable answer.

    `unanswered` (the call returned None: the answer never arrived) spends no
    attempt and writes nothing to the register. The exchange stays unsettled, is
    counted, is named on stderr, and is tried again on every run while its source
    still returns it (HOS-531: before it, a model outage spent the three attempts
    and settled the message without the model having read it). Only an answer
    that arrived and could not be parsed adds an attempt, and the third such
    answer settles the exchange as malformed.
    """
    if unanswered:
        print(f"commitments: no answer for {ex.message_key}; no attempt spent, tried again on the next run",
              file=sys.stderr)
        tally.unanswered += 1
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        attempts = mark_processed(conn, ex.message_key, "retry")
        final = attempts >= MAX_ATTEMPTS
        if final:
            for cand in wide or []:
                add_drop(conn, ex.thread_key, ex.message_key, {"wide": cand, "source": ex.source}, "malformed")
                tally.drops += 1
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    if final:
        tally.malformed_final += 1
    else:
        tally.malformed_retry += 1


# ============================================================
# Reading window
# ============================================================

def _watermark(conn, source: str) -> datetime | None:
    if conn is None:
        return None
    row = conn.execute("SELECT watermark FROM runs WHERE source=? ORDER BY id DESC LIMIT 1",
                       (source,)).fetchone()
    return datetime.fromisoformat(row["watermark"]) if row else None


def _settled(conn) -> set[str]:
    if conn is None:
        return set()
    return {r["message_key"] for r in conn.execute(
        "SELECT message_key FROM processed WHERE state IN ('done','malformed')")}


def floor_for(conn, source: str, since: datetime | None, now: datetime) -> datetime:
    """Decision 11, a union: newer than the watermark, plus any message of the last 7 days
    not yet settled (the settled set removes those); first run 24 hours."""
    if since is not None:
        return since
    mark = _watermark(conn, source)
    if mark is None:
        return now - FIRST_RUN_WINDOW
    return min(mark, now - RECHECK_WINDOW)


def build_exchanges(source: str, floor: datetime, settled: set[str], tz
                    ) -> tuple[list[Exchange], datetime | None]:
    """The exchanges of one source whose message is at or after `floor` and not settled,
    and the oldest time read where a per-chat ceiling stopped the read (else None)."""
    if source == "mail":
        return [ex for ex, at in read_mail(floor, tz) if ex.message_key not in settled], None
    if source == "meeting":
        return [ex for ex in read_meeting(floor, tz) if ex.message_key not in settled], None
    if source == "telegram":
        messages, header_of, ceiling_at = read_telegram(floor, tz)
        wanted = {m.key for m in messages if m.at >= floor and m.key not in settled}
        return _chat_exchanges("telegram", header_of, messages, wanted), ceiling_at
    messages, header_of, thread_context, ceiling_at = read_mattermost(floor, tz)
    wanted = {m.key for m in messages if m.at >= floor and m.key not in settled}
    by_key = {m.key: m for m in messages}

    def context_of(m: Message) -> list[Message]:
        if m.key in thread_context:
            return thread_context[m.key]
        # a post outside any thread: the earlier top-level posts of its channel
        return [o for o in sorted(by_key.values(), key=lambda o: o.at)
                if o.thread_key == m.thread_key and o.at <= m.at and o.key != m.key]
    return _chat_exchanges("mattermost", header_of, messages, wanted, context_of), ceiling_at


def new_watermark(conn, exchanges: list[Exchange], old: datetime | None,
                  ceiling_at: datetime | None = None) -> datetime | None:
    """The oldest unsettled exchange's time; when every one is settled, the newest time
    read, never earlier than the old watermark. Never past `ceiling_at`, the oldest
    time read in a chat whose ceiling stopped the read."""
    settled = _settled(conn)
    open_ones = [ex.at for ex in exchanges if ex.message_key not in settled]
    if open_ones:
        mark = min(open_ones)
    else:
        newest = max((ex.at for ex in exchanges), default=None)
        mark = max((t for t in (old, newest) if t is not None), default=None)
    if ceiling_at is not None and (mark is None or mark > ceiling_at):
        mark = ceiling_at
    return mark


# ============================================================
# Model routing
# ============================================================

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect, so the bearer key never follows a 3xx to another origin;
    the 3xx arrives as an HTTPError."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def direct_submit(host: str, key: str):
    """A submit with the contract of `inference_queue.submit_and_wait`, sent straight to `host`.
    Never follows a redirect; the key never appears in a printed error."""
    opener = urllib.request.build_opener(_NoRedirect)

    def submit(model: str, request_body: dict, deadline: str, timeout_s: float) -> dict | None:
        from scripts.utils.user_agent import user_agent
        req = urllib.request.Request(  # noqa: S310 - scheme checked by submit_for
            f"{host}/api/v1/chat/completions", method="POST",
            data=json.dumps(dict(request_body, model=model)).encode("utf-8"),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                     "User-Agent": user_agent()})
        try:
            with opener.open(req, timeout=timeout_s) as resp:  # noqa: S310
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:  # HTTP, connection, timeout, JSON
            text = str(exc).replace(key, "<key>")
            print(f"commitments: direct call failed: {type(exc).__name__}: {text[:200]}", file=sys.stderr)
            return None
    return submit


def submit_for(source: str, inference_queue):
    """(submit, model) for one source: the queue, or for `meeting` the host in
    COMMITMENTS_MEETING_HOST when set. None when that host is set without a key."""
    if source != "meeting":
        return inference_queue.submit_and_wait, current_model()
    host = load_api_key("COMMITMENTS_MEETING_HOST", required=False).strip().rstrip("/")
    if not host:
        return inference_queue.submit_and_wait, current_model()
    if not host.startswith(("http://", "https://")):
        raise BadArgument("COMMITMENTS_MEETING_HOST must start with http:// or https://")
    key = load_api_key("COMMITMENTS_MEETING_API_KEY", required=False).strip()
    if not key:
        print("commitments: COMMITMENTS_MEETING_API_KEY is not set", file=sys.stderr)
        return None
    if not key.isprintable() or not key.isascii():
        raise BadArgument("COMMITMENTS_MEETING_API_KEY contains a character that is not printable ASCII")
    model = load_api_key("COMMITMENTS_MEETING_MODEL", required=False).strip() or current_model()
    return direct_submit(host, key), model


# ============================================================
# Commands
# ============================================================

def cmd_preview(args, since: datetime | None, tz) -> int:
    """`extract --preview FILE`: the meeting source over --since into an in-memory register."""
    if args.source != "meeting":
        raise BadArgument("--preview requires --source meeting")
    if since is None:
        raise BadArgument("--preview requires --since")
    if args.dry_run:
        raise BadArgument("--preview cannot be combined with --dry-run")
    if _slot1_empty(["meeting"]):
        return 2
    from scripts.utils import inference_queue
    from scripts.utils.atomic import atomic_write_text
    from scripts.utils.inference_host import InferenceHostUnavailable

    choice = submit_for("meeting", inference_queue)
    if choice is None:
        return 1
    submit, model = choice
    host = load_api_key("COMMITMENTS_MEETING_HOST", required=False).strip().rstrip("/") or "inference-queue"
    deadline = (datetime.now(timezone.utc) + RUN_DEADLINE).astimezone(tz).isoformat(timespec="seconds")
    try:
        exchanges, _ = build_exchanges("meeting", since, set(), tz)
    except SourceError as exc:
        print(f"commitments: {exc}", file=sys.stderr)
        return 1
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    tally = Tally()
    try:
        for ex in sorted(exchanges, key=lambda e: e.at):
            try:
                process(conn, ex, deadline, tally, submit, model)
            except (inference_queue.QueueRefused, InferenceHostUnavailable) as exc:
                print(f"commitments: the inference queue refused: {exc}", file=sys.stderr)
                return 1
        result = {"source": "meeting", "since": since.isoformat(), "model": model, "host": host,
                  "exchanges": len(exchanges), "calls": tally.calls, "answered": tally.answered,
                  "entries": [dict(r) for r in conn.execute("SELECT * FROM entries ORDER BY first_seen, id")],
                  "drops": [dict(r) for r in conn.execute("SELECT * FROM drops ORDER BY id")],
                  "review": [dict(r) for r in conn.execute("SELECT * FROM review ORDER BY id")]}
    finally:
        conn.close()
    atomic_write_text(Path(args.preview), json.dumps(result, ensure_ascii=False, indent=2) + "\n", mode=0o600)
    d = vars(tally)
    print(f"meeting: {d['exchanges']} exchange(s), {d['done']} done, {d['unanswered']} unanswered, "
          f"{d['malformed_retry']} malformed (will retry), {d['malformed_final']} malformed for good; "
          f"entries {d['new']} new, {d['updated']} updated, {d['closed']} closed"
          f" ({d['calendar']} calendar acceptance(s) by rule); "
          f"{d['drops']} dropped, {d['reviews']} to review; "
          f"{sum(ex.over_cap for ex in exchanges)} over {TEXT_CAP} with the new message kept whole")
    if tally.calls and not tally.answered:
        print("commitments: every queue call of this run returned no answer", file=sys.stderr)
        return 1
    return 0


def cmd_extract(args) -> int:
    if _slot1_empty([args.source] if args.source else list(DEFAULT_SOURCES)):
        return 2
    from scripts.utils import inference_queue
    from scripts.utils.inference_host import InferenceHostUnavailable

    tz = get_default_tz()
    now = datetime.now(timezone.utc)
    run_start = time.monotonic()
    since = None
    if args.since:
        try:
            since = datetime.fromisoformat(args.since)
        except ValueError as exc:
            raise BadArgument(f"--since {args.since!r} is not an ISO date") from exc
        if since.tzinfo is None:
            since = since.replace(tzinfo=tz)
    if args.preview:
        return cmd_preview(args, since, tz)
    sources = [args.source] if args.source else list(DEFAULT_SOURCES)
    deadline = (now + RUN_DEADLINE).astimezone(tz).isoformat(timespec="seconds")
    conn = connect_readonly() if args.dry_run else connect()
    failed_source = False
    tally = Tally()
    try:
        settled = _settled(conn)
        for index, source in enumerate(sources):
            # The source's turn starts before its read, so a slow read counts against it;
            # a source that finishes early leaves its time to the later ones.
            turn_start = time.monotonic()
            remaining = RUN_BUDGET.total_seconds() - (turn_start - run_start)
            allowance_end = turn_start + remaining / (len(sources) - index)
            used_up = remaining <= 0
            floor = floor_for(conn, source, since, now)
            try:
                exchanges, ceiling_at = build_exchanges(source, floor, settled, tz)
            except SourceError as exc:
                print(f"commitments: {exc}", file=sys.stderr)
                failed_source = True
                continue
            if args.dry_run:
                largest = max((len(ex.text) for ex in exchanges), default=0)
                print(f"{source}: {len(exchanges)} exchange(s) since {floor.astimezone(tz).isoformat(timespec='minutes')}"
                      f", largest text {largest} characters, "
                      f"{sum(ex.over_cap for ex in exchanges)} over {TEXT_CAP} with the new message kept whole, "
                      f"{sum(ex.acceptance is not None for ex in exchanges)} calendar acceptance(s) for the rule")
                continue
            choice = submit_for(source, inference_queue)
            if choice is None:
                return 1
            submit, model = choice
            before = Tally(**vars(tally))
            ordered = sorted(exchanges, key=lambda e: e.at)
            started = 0
            for ex in ordered:
                if time.monotonic() >= allowance_end:
                    break
                started += 1
                try:
                    process(conn, ex, deadline, tally, submit, model)
                except (inference_queue.QueueRefused, InferenceHostUnavailable) as exc:
                    print(f"commitments: the inference queue refused: {exc}", file=sys.stderr)
                    return 1
            left = len(ordered) - started
            if left or used_up:
                print(f"commitments: {source}: run budget reached, {left} exchange(s) left for the next run",
                      file=sys.stderr)
            if since is None:
                mark = new_watermark(conn, exchanges, _watermark(conn, source), ceiling_at) or floor
                conn.execute("INSERT INTO runs (source, watermark, at) VALUES (?,?,?)",
                             (source, mark.isoformat(), now_iso()))
            d = {k: getattr(tally, k) - getattr(before, k) for k in vars(tally)}
            print(f"{source}: {d['exchanges']} exchange(s), {d['done']} done, {d['unanswered']} unanswered, "
                  f"{d['malformed_retry']} malformed (will retry), {d['malformed_final']} malformed for good; "
                  f"entries {d['new']} new, {d['updated']} updated, {d['closed']} closed"
                  f" ({d['calendar']} calendar acceptance(s) by rule); "
                  f"{d['drops']} dropped, {d['reviews']} to review; "
                  f"{sum(ex.over_cap for ex in exchanges)} over {TEXT_CAP} with the new message kept whole")
    finally:
        if conn is not None:
            conn.close()
    if not args.dry_run and tally.calls and not tally.answered:
        # Before the failed-source test: with no answer at all a restart repeats
        # the run for nothing, whatever else failed (HOS-531).
        print("commitments: every queue call of this run returned no answer", file=sys.stderr)
        return 3  # the unit does not restart on 3 (RestartPreventExitStatus); it fails and alerts
    if failed_source:
        return 1
    return 0


def cmd_list(args) -> int:
    conn = connect_readonly()
    if conn is None:
        print("no register yet")
        return 0
    with conn:
        sql = ("SELECT * FROM entries ORDER BY due IS NULL, due, id" if args.all else
               "SELECT * FROM entries WHERE status='open' ORDER BY due IS NULL, due, id")
        rows = conn.execute(sql).fetchall()
    for r in rows:
        links = ", ".join(json.loads(r["source_links"]))
        print(f"{r['id']}  {r['status']:<4}  {r['direction']:<6}  due {r['due'] or '-':<10}  "
              f"{r['owner']} -> {r['counterparty']}: {r['what']}  [{r['source']}: {links}]"
              + (f"  done by {r['evidence_link']}" if r["evidence_link"] else ""))
    print(f"{len(rows)} {'entries' if args.all else 'open entries'}")
    return 0


def _existing_db() -> sqlite3.Connection:
    if not db_path().is_file():
        raise BadArgument("no register yet")
    return connect()


def cmd_done(args) -> int:
    if not ENTRY_ID.match(args.id):
        raise BadArgument(f"{args.id!r} is not an entry id (C-000001)")
    conn = _existing_db()
    try:
        row = conn.execute("SELECT status FROM entries WHERE id=?", (args.id,)).fetchone()
        if row is None:
            raise BadArgument(f"no entry {args.id}")
        conn.execute("UPDATE entries SET status='done', evidence_link=COALESCE(evidence_link, 'operator'),"
                     " updated=? WHERE id=?", (now_iso(), args.id))
    finally:
        conn.close()
    print(f"{args.id} done")
    return 0


def cmd_review(args) -> int:
    if args.live:
        if args.action is not None:
            raise BadArgument("--live takes no action or id")
        conn = connect_readonly()
        if conn is None:
            print("no register yet")
            return 0
        with conn:
            items = live_review(conn)
        for item in items:
            print(live_review_line(item))
        print(f"{len(items)} to confirm")
        return 0
    if args.action is None:
        conn = connect_readonly()
        if conn is None:
            print("no register yet")
            return 0
        with conn:
            rows = conn.execute("SELECT * FROM review WHERE state='open' ORDER BY id").fetchall()
        for r in rows:
            c = json.loads(r["candidate"])
            v, w = c.get("verdict") or {}, c.get("wide") or {}
            print(f"{r['id']}  rule {r['rule']}  {v.get('owner')} -> {v.get('counterpart')}: {v.get('what')}"
                  f"  quote {w.get('quote')!r}  keep={v.get('keep')} reason={v.get('drop_reason')}"
                  f"  [{r['message_key']}]")
        print(f"{len(rows)} to review")
        return 0
    if args.id is None or not REVIEW_ID.match(args.id):
        raise BadArgument(f"{args.id!r} is not a review id (R-000001)")
    conn = _existing_db()
    try:
        row = conn.execute("SELECT * FROM review WHERE id=?", (args.id,)).fetchone()
        if row is None or row["state"] != "open":
            raise BadArgument(f"no open review item {args.id}")
        c = json.loads(row["candidate"])
        conn.execute("BEGIN IMMEDIATE")
        try:
            if args.action == "keep":
                outcome = upsert_entry(conn, c.get("source") or "", c.get("thread_key") or "",
                                       row["message_key"], c.get("verdict") or {}, open_only=True)
                conn.execute("UPDATE review SET state='kept' WHERE id=?", (args.id,))
            else:
                add_drop(conn, c.get("thread_key"), row["message_key"], c,
                         (c.get("verdict") or {}).get("drop_reason") or "review")
                conn.execute("UPDATE review SET state='dropped' WHERE id=?", (args.id,))
                outcome = "dropped"
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    print(f"{args.id} {'kept, entry ' + outcome if args.action == 'keep' else 'dropped'}")
    return 0


def cmd_sieve(args) -> int:
    """`commitments.py sieve run|check|report|mode` (HOS-451); no model call."""
    from scripts.utils import commitments_sieve
    return commitments_sieve.cli(args, build_exchanges, connect_readonly, get_default_tz())


def cmd_anon(args) -> int:
    """`commitments.py anon run|sample` (HOS-455): anonymised copies on the local model; sends nothing."""
    from scripts.utils import commitments_anon, inference_queue
    if args.anon_cmd == "sample":
        return commitments_anon.cmd_sample(args)
    # `--no-model` makes no model call, so it runs with an empty slot.
    if not args.no_model and _slot1_empty(["anon"]):
        return 2
    tz = get_default_tz()
    deadline = (datetime.now(timezone.utc) + RUN_DEADLINE).astimezone(tz).isoformat(timespec="seconds")
    return commitments_anon.cmd_run(args, build_exchanges, tz, inference_queue.submit_and_wait, current_model(), _body,
                                    QUEUE_TIMEOUT_S, next(rx for rx, rep in SECRET if rep == "[BLANKED-IBAN]"), deadline)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    ex = sub.add_parser("extract", help="read the sources and extract commitments on the local model")
    ex.add_argument("--source", choices=SOURCES)
    ex.add_argument("--since", help="ISO date or datetime; overrides the watermark")
    ex.add_argument("--dry-run", action="store_true", help="build the exchanges, print counts, submit and write nothing")
    ex.add_argument("--preview", metavar="FILE",
                    help="run one source over --since into an in-memory register and write the result as JSON to FILE;"
                         " the register is not touched")
    ls = sub.add_parser("list", help="the open entries")
    ls.add_argument("--all", action="store_true", help="done entries too")
    dn = sub.add_parser("done", help="mark an entry done")
    dn.add_argument("id")
    rv = sub.add_parser("review", help="the candidates held for the operator")
    rv.add_argument("action", nargs="?", choices=("keep", "drop"))
    rv.add_argument("id", nargs="?")
    rv.add_argument("--live", action="store_true",
                    help="only the rows to confirm: no rule b not_a_promise, one line per thread and quote")
    from scripts.utils import commitments_sieve
    commitments_sieve.add_parser(sub)
    from scripts.utils import commitments_anon
    commitments_anon.add_parser(sub)
    return ap


def main(argv=None) -> int:
    ap = build_parser()
    try:
        args = ap.parse_args(argv)
    except SystemExit as exc:  # argparse exits 2 on a bad argument already; keep its code
        return int(exc.code or 0)
    handlers = {"extract": cmd_extract, "list": cmd_list, "done": cmd_done, "review": cmd_review,
                "sieve": cmd_sieve, "anon": cmd_anon}
    try:
        return handlers[args.cmd](args)
    except BadArgument as exc:
        print(f"commitments: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
