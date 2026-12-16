"""telegram_bridge.py - the Telegram bridge's logic, without network or Herdr calls (HOS-408, HOS-432).

`scripts/telegram-bridge.py` is the daemon; this module is what it decides
with: what Claude's last answer is, whether it carries an action section for
the operator, whether a screen shows a menu or a permission prompt, how each
alert reads, and the SQLite store that holds the watched sessions and the
Lific comments already alerted.

Since HOS-432 (operator decision 2026-11-26) the bridge only sends alerts to
the operator's own chat; it reads nothing from Telegram and types nothing into
any session. The operator acts in Herdr Mobile.

Every function here is pure or touches only the store, so a reproduction run
drives the daemon's real loop with a fake bot and a fake Herdr seam.

NOT MEASURED, and built from the best reading available on 2026-11-22: the
screen text of a Claude Code choice menu and of a permission prompt under
either Herdr version (no capture exists: every session runs with
`--dangerously-skip-permissions`). The parser below refuses anything that
does not carry the dialog's own footer, so a numbered list in Claude's prose
never becomes an alert.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# ============================================================
# Configuration
# ============================================================

#: A finished HELM turn alerts after this many minutes unanswered (the operator's v3 decision 4).
DEFAULT_IDLE_MINUTES = 3
#: Minutes after an alert before the one repeat reminder; 0 means no repeat
#: reminder, the operator's decision of 2026-12-04 (HOS-477), the default since
#: HOS-573 so that it no longer hangs on a settings line.
DEFAULT_REMIND_MINUTES = 0
#: How often the Lific board is read for yard comments waiting on HELM.
DEFAULT_LIFIC_SECONDS = 120
#: Lines of a dialog's question or of an action section an alert quotes.
QUOTE_LINES = 3
#: One quoted line is cut to this many characters; an alert stays far below
#: Telegram's 4096 (DOCUMENTED, bots/api/methods/sendmessage.md).
LINE_LIMIT = 300
ALERT_LIMIT = 3500
#: The last line of every A1 to A3 alert.
OPEN_HERDR = "Open Herdr to answer."
#: Values of TELEGRAM_BRIDGE_SESSION_ALERTS that switch the session alerts off.
OFF_VALUES = frozenset({"off", "false", "0", "no"})

# The action section of an answer (A2): the heading and the "nothing waits"
# opening an output style that leads with the operator's action writes;
# compared case-insensitively.
ACTION_HEADINGS = ("Your action",)
NOTHING_WAITS = ("Nothing is waiting on you",)


def session_alerts_enabled(value: str | None) -> bool:
    """False only for off, false, 0 or no (any case, stripped); empty or unset means on."""
    return (value or "").strip().lower() not in OFF_VALUES


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ============================================================
# Claude's last answer
# ============================================================

def _records(path: Path) -> list[dict]:
    out = []
    with path.open("rb") as fh:
        for raw in fh:
            try:
                rec = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                # The harness appends while this reads: a torn last line is ordinary.
                logger.debug("telegram_bridge: unparseable transcript line in %s skipped", path.name)
                continue
            if isinstance(rec, dict):
                out.append(rec)
    return out


def last_turn(path: Path) -> tuple[str | None, str]:
    """`(turn uuid, answer text)` of the newest turn in a transcript.

    The turn is the newest `user` record with a `promptSource`; the answer is
    the text blocks of every `assistant` record after it, joined. `(None, "")`
    when the transcript has no turn yet.
    """
    turn, parts = None, []
    for rec in _records(path):
        if rec.get("type") == "user" and isinstance(rec.get("promptSource"), str):
            turn, parts = rec.get("uuid"), []
            continue
        if rec.get("type") != "assistant" or turn is None:
            continue
        content = (rec.get("message") or {}).get("content")
        if isinstance(content, list):
            parts += [b.get("text", "") for b in content
                      if isinstance(b, dict) and b.get("type") == "text" and b.get("text")]
    return turn, "\n\n".join(p.strip() for p in parts if p.strip())


def _is_action_heading(line: str) -> bool:
    # The trailing "." too, beyond HOS-432's rule: the output style writes its
    # heading with a full stop.
    core = line.lstrip("#* ").rstrip("*:. ")
    return core.casefold() in {h.casefold() for h in ACTION_HEADINGS}


def _ends_section(line: str) -> bool:
    stripped = line.strip()
    return stripped.startswith("#") or (
        len(stripped) > 4 and stripped.startswith("**") and stripped.endswith("**"))


def action_section(answer: str) -> list[str] | None:
    """The non-empty lines of the answer's action section, or None. An alert quotes QUOTE_LINES.

    The heading is a line that, stripped of leading `#`, `*` and spaces and of
    trailing `*`, `:`, `.` and spaces, is one of ACTION_HEADINGS (any case). The body
    runs to the next line starting with `#`, the next wholly bold line, or the
    end. None when there is no heading, the body is empty, or its first
    non-empty line (without `*`) opens with one of NOTHING_WAITS.

    The LAST heading counts (HOS-432 review round 2): one turn can hold several
    assistant messages, each with its own action section, and only the newest
    says what still waits; an earlier request it superseded never alerts.
    """
    lines = answer.splitlines()
    start = next((i for i in range(len(lines) - 1, -1, -1) if _is_action_heading(lines[i])), None)
    if start is None:
        return None
    body: list[str] = []
    for line in lines[start + 1:]:
        if _ends_section(line):
            break
        if line.strip():
            body.append(line.strip())
    if not body:
        return None
    first = body[0].replace("*", "").strip().casefold()
    if any(first.startswith(phrase.casefold()) for phrase in NOTHING_WAITS):
        return None
    return body


_PUSH_COMMIT = re.compile(r"\b(push|pushed|pushing|commit|commits|committed)\b", re.IGNORECASE)
_OTHER_ASK = re.compile(r"\?|\b(merge|merged|answer|decide|decision|choose|choice|reply|review|send|sent|delete|remove|rotate|install|restart|cancel|key|password)\b", re.IGNORECASE)
#: Where one clause of an action line ends: sentence punctuation, a comma, or a joining word.
_CLAUSE_END = re.compile(r"[.;:!,]|\s(?:and|then|also|plus|but)\s", re.IGNORECASE)
#: A clause that only says who waits or what stays stopped.
_WAITS = re.compile(r"\b(wait|waits|waiting|stays|stopped|until)\b", re.IGNORECASE)
_HAS_LETTER = re.compile(r"[^\W\d_]")


def _push_or_commit_line(line: str) -> bool:
    """True when the line has no `_OTHER_ASK` word and every clause names a push or commit or only says who waits."""
    if _OTHER_ASK.search(line):
        return False
    clauses = [c for c in _CLAUSE_END.split(line) if _HAS_LETTER.search(c)]
    return (any(_PUSH_COMMIT.search(c) for c in clauses)
            and all(_PUSH_COMMIT.search(c) or _WAITS.search(c) for c in clauses))


def only_push_or_commit(body: list[str]) -> bool:
    """True when every line of an action section is a push or commit request and nothing else.

    Such a section sends no A2 (bot audit 2026-12-04, rec 2): a push or commit
    waits on the operator's word anyway and is not urgent. Since HOS-573 a line
    counts only when every clause of it names a push or a commit or says who
    waits (`_push_or_commit_line`); before, the word list `_OTHER_ASK` alone
    decided, and a second request in a word outside it sent no alert. Known
    limit: a second request inside one clause with no joining word, or in
    another language, is not seen.
    """
    return bool(body) and all(_push_or_commit_line(ln) for ln in body)


# ============================================================
# The screen: a menu or a permission prompt
# ============================================================

#: An option line of a Claude Code select menu: an optional cursor, a digit, a
#: dot, the label. NOT MEASURED against a real screen (module docstring).
_OPTION = re.compile(r"^\s*(?:[❯>]\s*)?(?P<n>[1-9])\.\s+(?P<label>\S.*?)\s*$")
#: The dialog footer that tells a live menu from a numbered list in prose. NOT
#: MEASURED; from the best reading of Claude Code's select dialog.
_MENU_FOOTER = re.compile(r"(?i)\b(enter to (select|confirm)|esc to (cancel|go back))\b")
_PERMISSION_Q = re.compile(r"(?i)^\s*do you want to (proceed|make this edit|create|run)\b.*\?\s*$")


_BOX = "│╭╮╰╯─┌┐└┘├┤ \t"


def _clean(line: str) -> str:
    """A screen line without the dialog's box-drawing frame; a frame-only line becomes empty."""
    return line.strip(_BOX).strip()


@dataclass(frozen=True)
class Menu:
    kind: str                       # "menu" or "permission"
    question: str
    options: tuple[tuple[str, str], ...]   # (digit, label)
    block: str                      # the lines the digest covers
    detail: str = ""                # for a permission prompt: the command shown

    @property
    def digest(self) -> str:
        return digest(self.block)

    def quote(self) -> list[str]:
        """Up to QUOTE_LINES lines of what the dialog asks: the question, then what it shows."""
        lines = [self.question] + [ln for ln in self.detail.splitlines() if ln.strip()]
        return lines[:QUOTE_LINES]


def parse_screen(screen: str) -> Menu | None:
    """The menu or permission prompt at the bottom of `screen`, or None.

    Requires, in the last 30 lines: a dialog footer (`_MENU_FOOTER`), at least
    two consecutive option lines numbered from 1 directly above it, and a
    question line above the options. A permission prompt is a menu whose
    question matches `_PERMISSION_Q`; its `detail` is the non-empty lines
    between the dialog's top and the question. Anything else is None, so prose
    never becomes an alert (Kimi finding 9).
    """
    lines = [_clean(ln) for ln in screen.splitlines()[-30:]]
    footer = next((i for i in range(len(lines) - 1, -1, -1) if _MENU_FOOTER.search(lines[i])), None)
    if footer is None:
        return None
    options: list[tuple[str, str]] = []
    i = footer - 1
    while i >= 0 and not lines[i]:
        i -= 1
    end = i
    while i >= 0:
        m = _OPTION.match(lines[i])
        if not m:
            break
        options.insert(0, (m.group("n"), m.group("label")))
        i -= 1
    if len(options) < 2 or [n for n, _ in options] != [str(k) for k in range(1, len(options) + 1)]:
        return None
    while i >= 0 and not lines[i]:
        i -= 1
    if i < 0:
        return None
    question = lines[i]
    if not question:
        return None
    top = i
    block = "\n".join(lines[top:end + 1])
    if _PERMISSION_Q.match(question):
        start = top - 1
        while start >= 0 and lines[start]:
            start -= 1
        detail = "\n".join(ln for ln in lines[start + 1:top] if ln)
        return Menu("permission", question, tuple(options),
                    "\n".join(lines[start + 1:end + 1]), detail)
    return Menu("menu", question, tuple(options), block)


# ============================================================
# The alert texts
# ============================================================

def _cut(line: str) -> str:
    line = line.strip()
    return line if len(line) <= LINE_LIMIT else line[:LINE_LIMIT - 3] + "..."


def alert_text(name: str, headline: str, quote: list[str]) -> str:
    """The session or yard name first, the headline, the quoted lines, then OPEN_HERDR."""
    text = "\n".join([name, headline, *(_cut(q) for q in quote), OPEN_HERDR])
    return text if len(text) <= ALERT_LIMIT else text[:ALERT_LIMIT - len(OPEN_HERDR) - 5] + "...\n" + OPEN_HERDR


def minutes(seconds: float) -> int:
    return max(0, int(seconds // 60))


# ============================================================
# The store
# ============================================================

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (name TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS sessions (
    key TEXT PRIMARY KEY, name TEXT NOT NULL, backend TEXT NOT NULL, pane TEXT NOT NULL,
    checkout TEXT NOT NULL, incarnation TEXT, is_helm INTEGER NOT NULL,
    waiting_since REAL, closed_at REAL, seen_at REAL,
    episode_digest TEXT, alerted_at REAL, reminded_at REAL);
CREATE TABLE IF NOT EXISTS lific_seen (issue TEXT PRIMARY KEY, seq INTEGER, label TEXT, at REAL);
CREATE TABLE IF NOT EXISTS lific_pending (issue TEXT PRIMARY KEY, seq INTEGER, label TEXT, first_seen REAL);
CREATE TABLE IF NOT EXISTS a2_sent (digest TEXT PRIMARY KEY, at REAL);
"""

#: Columns a store made before HOS-432 lacks: added by ALTER TABLE, so its rows
#: stay. The columns only the removed two-way features used stay in such a file
#: and are neither written nor read.
_ADDED_COLUMNS = (
    ("sessions", "episode_digest", "TEXT"),
    ("sessions", "alerted_at", "REAL"),
    ("sessions", "reminded_at", "REAL"),
)

_SESSION_COLS = frozenset({
    "name", "backend", "pane", "checkout", "incarnation", "is_helm", "waiting_since",
    "closed_at", "seen_at", "episode_digest", "alerted_at", "reminded_at"})

#: Clears an episode: what a session that stopped waiting is set to.
NO_EPISODE = {"episode_digest": None, "alerted_at": None, "reminded_at": None}


class Store:
    """One SQLite file, WAL mode; every write commits before the caller acts on it."""

    def __init__(self, path: Path | str, *, db: sqlite3.Connection | None = None):
        self.path = path
        self.db = db or sqlite3.connect(str(path), timeout=10, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        if db is None:
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(_SCHEMA)
        for table, column, decl in _ADDED_COLUMNS:
            have = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if column not in have:
                # Names from the constant above only, never from a value.
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")

    @classmethod
    def in_memory_copy(cls, path: Path) -> Store:
        """A private in-memory copy of the store at `path` (an empty one when absent), for a dry run."""
        mem = sqlite3.connect(":memory:", isolation_level=None)
        if Path(path).is_file():
            src = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
            try:
                src.backup(mem)
            finally:
                src.close()
        return cls(":memory:", db=mem)

    def close(self) -> None:
        self.db.close()

    # kv
    def get(self, name: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT value FROM kv WHERE name=?", (name,)).fetchone()
        return row["value"] if row else default

    def put(self, name: str, value: str) -> None:
        self.db.execute("INSERT INTO kv(name, value) VALUES(?, ?) ON CONFLICT(name) "
                        "DO UPDATE SET value=excluded.value", (name, value))

    # sessions
    def sessions(self, *, open_only: bool = True) -> list[sqlite3.Row]:
        if open_only:
            return self.db.execute("SELECT * FROM sessions WHERE closed_at IS NULL "
                                   "ORDER BY is_helm DESC, name").fetchall()
        return self.db.execute("SELECT * FROM sessions ORDER BY is_helm DESC, name").fetchall()

    def session(self, key: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM sessions WHERE key=?", (key,)).fetchone()

    def upsert_session(self, key: str, **fields) -> None:
        """Insert or update one session row; every column name is checked against `_SESSION_COLS`.

        The SQL is assembled from those checked names only, never from a value,
        and every value is a bound parameter.
        """
        bad = set(fields) - _SESSION_COLS
        if bad:
            raise ValueError(f"unknown session columns {sorted(bad)}")
        if self.session(key) is None:
            cols = ["key", *fields]
            sql = "INSERT INTO sessions(%s) VALUES(%s)" % (  # noqa: S608 # nosec B608 - checked names
                ", ".join(cols), ", ".join("?" for _ in cols))
            self.db.execute(sql, (key, *fields.values()))
            return
        if fields:
            sql = "UPDATE sessions SET %s WHERE key=?" % ", ".join(  # noqa: S608 # nosec B608 - checked names
                f"{k}=?" for k in fields)
            self.db.execute(sql, (*fields.values(), key))

    # lific
    def lific_primed(self) -> bool:
        """Whether a first Lific read was recorded: a row exists, or the first read found none."""
        if self.get("lific_primed") == "1":
            return True
        return self.db.execute("SELECT 1 FROM lific_seen LIMIT 1").fetchone() is not None

    def lific_seen(self, issue: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM lific_seen WHERE issue=?", (issue,)).fetchone()

    def mark_lific(self, issue: str, seq: int, label: str, at: float) -> None:
        self.db.execute("INSERT INTO lific_seen(issue, seq, label, at) VALUES(?,?,?,?) "
                        "ON CONFLICT(issue) DO UPDATE SET seq=excluded.seq, label=excluded.label, "
                        "at=excluded.at", (issue, seq, label, at))

    def lific_pending_rows(self) -> list[sqlite3.Row]:
        """Waits seen but not yet alerted: a non-escalate label before its 30-minute fallback."""
        return self.db.execute("SELECT * FROM lific_pending").fetchall()

    def set_lific_pending(self, issue: str, seq: int, label: str, first_seen: float) -> None:
        self.db.execute("INSERT OR REPLACE INTO lific_pending(issue, seq, label, first_seen) "
                        "VALUES(?,?,?,?)", (issue, seq, label, first_seen))

    def drop_lific_pending(self, issue: str) -> None:
        self.db.execute("DELETE FROM lific_pending WHERE issue=?", (issue,))

    # a2_sent: rows are never deleted; one older than a day simply does not suppress
    def a2_sent_at(self, digest: str) -> float | None:
        row = self.db.execute("SELECT at FROM a2_sent WHERE digest=?", (digest,)).fetchone()
        return row["at"] if row else None

    def mark_a2_sent(self, digest: str, at: float) -> None:
        self.db.execute("INSERT OR REPLACE INTO a2_sent(digest, at) VALUES(?,?)", (digest, at))
