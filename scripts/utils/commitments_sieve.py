"""The commitment sieve (HOS-451): a deterministic gate in front of the S2 extractor.

One question per exchange: is there even a faint sign of a commitment here? No
model call, no network call; the same exchange and the same version give the
same answer. Its one duty is never to hide a commitment, so every doubt passes
(fail-open), and in version 1 nothing removes a flag (union only).

Modes, read from the sieve configuration under the registry name `commitments`
(`sieve/config.yaml`, key `mode`):

    off     the default when nothing is configured: the sieve does not run
    shadow  the sieve decides and logs, and every exchange is still processed
    skip    an unflagged exchange outside the audit sample is not processed

Files, all under the registry name `commitments`, in `sieve/`:

    config.yaml                 mode, audit_salt, audit_rate
    lexicon.yaml                lexicon_version, updated, entries (spec section 4)
    regression-local.jsonl      real exchanges; never leaves the machine
    regression-shareable.jsonl  synthetic exchanges only
    log/YYYY-MM-DD.jsonl        one decision record per exchange, append-only,
                                no message text and no names

A missing or broken lexicon, or one that fails its own examples or the
regression sets at load, makes the sieve pass everything (`lexicon_invalid`).

The lexicon entry, the signal families A to K, the structural rules S1 to S5
and the fail-open reasons are those of the HOS-451 specification (registry name
`drafts`, 2026-11-28-1115_hos451-sieve-spec), whose ten open questions the
operator settled on 2026-11-28 with the specification's recommendations.

This file is ASCII on purpose (M054): every Cyrillic letter it needs is written
as a \\u escape.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

RULES_VERSION = 1            # raised whenever a structural rule or the normalisation changes
MODES = ("off", "shadow", "skip")
DEFAULT_MODE = "off"
DEFAULT_AUDIT_RATE = 0.2
SHORT_TOKENS = 5
OVERSIZE_CHARS = 200_000
FUZZY_MIN = 6

FAMILIES = tuple("ABCDEFGHIJK")
KINDS = ("token", "stem", "phrase", "regex")
POSITIONS = ("anywhere", "message_start", "whole_message")
STATUSES = ("active", "retiring", "retired")
LANGS = ("en", "ru", "ru-latn", "any")
ENTRY_FIELDS = ("id", "family", "lang", "kind", "pattern", "position", "status", "since",
                "proposed_by", "approved", "origin", "must_fire")

# Zones. Lexicon rules count in a COUNTING zone only: the new message, its subject,
# and for mail the quoted history (spec section 2, "Cues count anywhere in the
# message, quoted history included"). Chat context does not count on its own,
# because S2 builds one exchange per new message, so every earlier message is the
# FOCUS of its own exchange; context reaches the decision only through S1, S2, S4.
FOCUS, CONTEXT, QUOTED, SUBJECT = "focus", "context", "quoted", "subject"
COUNTING = (FOCUS, QUOTED, SUBJECT)

FAIL_OPEN_ORDER = ("parse_error", "lexicon_invalid", "oversize", "unusual_format", "no_text",
                   "unknown_language", "parent_missing", "short_no_context", "short_after_request")

RUN_ID = uuid.uuid4().hex[:12]

# ============================================================
# The exchange the sieve reads
# ============================================================


@dataclass
class SieveMessage:
    id: str
    author: str
    text: str
    zone: str                  # focus, context or quoted
    kind: str = "text"         # text, calendar_response, media, voice, forwarded, other
    reply_to: str | None = None


@dataclass
class SieveExchange:
    source: str
    exchange_id: str
    thread_id: str
    messages: list[SieveMessage]
    subject: str = ""
    parent_present: bool = True


def exchange_from_dict(d: dict) -> SieveExchange:
    """A regression line's exchange: {source, subject?, messages: [{id?, author, text, zone, kind?}]}."""
    msgs = [SieveMessage(str(m.get("id") or f"m{i}"), str(m.get("author") or ""), str(m.get("text") or ""),
                         str(m.get("zone") or FOCUS), str(m.get("kind") or "text"), m.get("reply_to"))
            for i, m in enumerate(d["messages"])]
    return SieveExchange(str(d.get("source") or "synthetic"), str(d.get("id") or "x"),
                         str(d.get("thread_id") or "t"), msgs, str(d.get("subject") or ""),
                         bool(d.get("parent_present", True)))


# The S2 renderings this adapter reads (scripts/commitments.py, read 2026-11-29):
# chat text is one header line, then "[YYYY-MM-DD HH:MM] Sender: text" lines, the
# new message LAST; mail text is "Subject: ...", the From/Date/To/CC lines, the new
# part, then the quoted history from its first From:/Sent:/On ... wrote: line.
CHAT_LINE = re.compile(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}\] (.*?): (.*)$")
MAIL_HEADER = re.compile(r"^(From|Date|To|CC|Cc|Sent):\s?", re.I)
QUOTED_START = re.compile(r"^(From|Sent):\s|^On .+ wrote:\s*$|^-{2,}\s*Original Message|^_{8,}\s*$", re.I)
QUOTED_HEADER = re.compile(r"^\s*(From|Sent|To|Cc|Date|Subject):.*$|^\s*On .+ wrote:\s*$", re.I | re.M)
# The quoted header lines that carry no message at all (spec section 2: header lines are fields,
# never body text): they leave every family. A quoted Subject line stays, except for family D.
QUOTED_META = re.compile(r"^\s*(From|Sent|To|Cc|Date):.*$|^\s*On .+ wrote:\s*$", re.I | re.M)
CALENDAR_SUBJECT = re.compile(r"^(accepted|declined|tentative|tentatively accepted)\s*:", re.I)


def parse_chat(text: str, focus: str = "last", context_ids: list[str] | None = None,
               focus_id: str = "focus") -> list[SieveMessage]:
    """Chat lines into messages. focus="last": the last one is FOCUS (S2); "all": every one is."""
    msgs: list[list[str]] = []
    for line in text.splitlines():
        m = CHAT_LINE.match(line)
        if m:
            msgs.append([m.group(1), m.group(2)])
        elif msgs:
            msgs[-1][1] += "\n" + line
        # a line before the first message is the channel header, not a message
    if not msgs:
        raise ValueError("no chat message line in the exchange")
    ids = list(context_ids or [])
    out = []
    for i, (author, body) in enumerate(msgs):
        last = i == len(msgs) - 1
        zone = FOCUS if (focus == "all" or last) else CONTEXT
        mid = focus_id if last else (ids[i] if len(ids) == len(msgs) - 1 else f"c{i}")
        out.append(SieveMessage(mid, author.strip(), body, zone))
    return out


def parse_mail(text: str, focus_id: str = "focus") -> tuple[str, list[SieveMessage]]:
    """Mail into (subject, messages): the quoted history as one QUOTED message, the new part FOCUS."""
    lines = text.splitlines()
    subject = ""
    if lines and lines[0].startswith("Subject:"):
        subject = lines[0][len("Subject:"):].strip()
        lines = lines[1:]
    author = ""
    i = 0
    while i < len(lines) and i < 6 and MAIL_HEADER.match(lines[i]):
        if lines[i].lower().startswith("from:"):
            author = lines[i].split(":", 1)[1].strip()
        i += 1
    body = lines[i:]
    q = next((k for k, ln in enumerate(body) if QUOTED_START.match(ln)), len(body))
    new, quoted = "\n".join(body[:q]), "\n".join(body[q:])
    kind = "calendar_response" if CALENDAR_SUBJECT.match(subject) else "text"
    msgs = []
    if quoted.strip():
        msgs.append(SieveMessage("quoted", "quoted", quoted, QUOTED))
    msgs.append(SieveMessage(focus_id, author, new, FOCUS, kind))
    return subject, msgs


def from_s2(ex) -> SieveExchange:
    """S2's Exchange (scripts/commitments.py) onto the sieve's exchange.

    S2 keeps no reply-to id and drops messages without text before it builds an
    exchange, so `parent_present` is always True here and `unusual_format` cannot
    arise from this adapter (stated in the HOS-451 closing note).
    """
    thread = ex.thread_key
    if ex.source == "mail":
        subject, msgs = parse_mail(ex.text, ex.message_key)
        # the mail thread key is the normalised subject: message text, never logged
        thread = "mail:" + hashlib.sha256(thread.encode("utf-8")).hexdigest()[:16]
    else:
        subject, msgs = "", parse_chat(ex.text, "last", list(ex.context_keys), ex.message_key)
    return SieveExchange(ex.source, ex.message_key, thread, msgs, subject)


# ============================================================
# Normalisation and tokens
# ============================================================

CYR = "\u0400-\u04ff"
_VIDEO_URL = re.compile(r"(?:https?://)?\S*(?:zoom\.us|teams\.microsoft\.com|teams\.live\.com|meet\.google\.com"
                        r"|webex\.com|whereby\.com|meet\.jit\.si)\S*", re.I)
_URL = re.compile(r"(?:https?://|www\.)\S+", re.I)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_IP = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_PHONE = re.compile(r"(?<![\w:])\+?\d[\d ()-]{7,}\d(?!\w)")
_REPEAT = re.compile(r"([^\W\d_])\1+")
_TOKEN = re.compile(r":[a-z0-9_+-]+:|[^\W_]+|[\u2600-\u27bf\U0001f300-\U0001faff]")
_PLACEHOLDERS = {"urlph", "emailph", "ipph", "phoneph", "videolinkph"}


def normalise(text: str) -> str:
    """Lower case, yo to ye, repeated letters folded, URL/e-mail/IP/phone to placeholders.

    A video-call link becomes its own placeholder, `videolinkph`, so family I can
    match it after every other URL has lost its digits and its domain.
    """
    s = text.lower().replace("\u0451", "\u0435")
    s = _VIDEO_URL.sub(" videolinkph ", s)
    s = _URL.sub(" urlph ", s)
    s = _EMAIL.sub(" emailph ", s)
    s = _IP.sub(" ipph ", s)
    s = _PHONE.sub(lambda m: " phoneph " if sum(c.isdigit() for c in m.group(0)) >= 9 else m.group(0), s)
    return _REPEAT.sub(r"\1", s)


def tokens(norm: str) -> list[str]:
    return _TOKEN.findall(norm)


def lev1(a: str, b: str) -> bool:
    """Edit distance at most 1."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la > lb:
        a, b, la, lb = b, a, lb, la
    i = j = edits = 0
    while i < la and j < lb:
        if a[i] != b[j]:
            edits += 1
            if edits > 1:
                return False
            if la == lb:
                i += 1
            j += 1
        else:
            i += 1
            j += 1
    return edits + (lb - j) + (la - i) <= 1


def tok_match(tok: str, pat: str) -> bool:
    return tok == pat or (len(tok) >= FUZZY_MIN and len(pat) >= FUZZY_MIN - 1 and lev1(tok, pat))


def stem_match(tok: str, stem: str) -> bool:
    if tok.startswith(stem):
        return True
    if len(tok) < FUZZY_MIN:
        return False
    return any(lev1(tok[:n], stem) for n in (len(stem) - 1, len(stem), len(stem) + 1) if 0 < n <= len(tok))


# English function words for the language tag only (spec section 3).
_EN_WORDS_TEXT = """
a an the i you he she we they it me my your our us him her them is are was were be been am
do does did have has had will would can could should shall may might must not no yes ok okay
to of in on at for with from by about as and or but if so then than this that these those
there here what when where who why how which all any some just also please thanks thank
let lets sure get got go going see know need want time today tomorrow call meet send
very really too more much many only still already yet maybe nobody since
"""
EN_WORDS = frozenset(_EN_WORDS_TEXT.split())

_SCRIPT_CYR = re.compile(f"[{CYR}]")
_SCRIPT_LAT = re.compile(r"[a-z]")


def lang_of(norm: str, toks: list[str], translit: list, english: list = ()) -> str:
    """ru, ru-latn, en, mixed, unknown; `none` for a message with no letters at all."""
    letters = " ".join(t for t in toks if t not in _PLACEHOLDERS and not t.startswith(":"))
    cyr = len(_SCRIPT_CYR.findall(letters))
    lat = len(_SCRIPT_LAT.findall(letters))
    other = len([c for c in letters if c.isalpha()]) - cyr - lat
    if cyr == 0 and lat == 0:
        return "unknown" if other > 0 else "none"
    if cyr and lat and min(cyr, lat) / (cyr + lat) >= 0.2:
        return "mixed"
    if cyr > lat:
        return "ru"
    if other > lat:
        return "unknown"
    words = [t for t in toks if _SCRIPT_LAT.match(t)]
    if any(e.matches(norm, toks) for e in translit):
        return "ru-latn"
    if any(w in EN_WORDS for w in words) or any(e.matches(norm, toks) for e in english):
        return "en"
    return "unknown"


# ============================================================
# The lexicon
# ============================================================


class LexiconError(ValueError):
    """The lexicon cannot be used; the sieve then passes everything."""


@dataclass
class Entry:
    id: str
    family: str
    lang: str
    kind: str
    pattern: str
    position: str
    status: str
    must_fire: list
    toks: list[str] = field(default_factory=list)
    rx: re.Pattern | None = None

    def matches(self, norm: str, toks: list[str]) -> bool:
        if self.kind == "regex":
            if self.position == "whole_message":
                return bool(self.rx.fullmatch(norm.strip(" .!?,;")))  # type: ignore[union-attr]
            if self.position == "message_start":
                return bool(self.rx.match(norm.lstrip()))  # type: ignore[union-attr]
            return bool(self.rx.search(norm))  # type: ignore[union-attr]
        if not toks:
            return False
        if self.kind == "stem":
            if self.position == "anywhere":
                return any(stem_match(t, self.pattern) for t in toks)
            hit = stem_match(toks[0], self.pattern)
            return hit and (self.position == "message_start" or len(toks) == 1)
        pat = self.toks
        n = len(pat)
        if self.position == "whole_message":
            return len(toks) == n and all(tok_match(a, b) for a, b in zip(toks, pat, strict=True))
        if n > len(toks):
            return False
        starts = [0] if self.position == "message_start" else range(len(toks) - n + 1)
        return any(all(tok_match(toks[s + k], pat[k]) for k in range(n)) for s in starts)


@dataclass
class Lexicon:
    version: int
    sha256: str
    entries: list[Entry]

    @property
    def translit(self) -> list[Entry]:
        return [e for e in self.entries if e.lang == "ru-latn"]


def load_lexicon(path: Path) -> Lexicon:
    from scripts.utils import yamlio

    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise LexiconError(f"cannot read {path.name}: {exc}") from exc
    try:
        data = yamlio.safe_load(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - any parse failure is lexicon_invalid
        raise LexiconError(f"{path.name} is not parseable YAML: {type(exc).__name__}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("lexicon_version"), int) \
            or not isinstance(data.get("entries"), list):
        raise LexiconError(f"{path.name}: needs an integer lexicon_version and an entries list")
    seen: set[str] = set()
    entries = []
    for i, e in enumerate(data["entries"]):
        if not isinstance(e, dict):
            raise LexiconError(f"entry {i} is not a mapping")
        missing = [k for k in ENTRY_FIELDS if k not in e]
        if missing:
            raise LexiconError(f"entry {e.get('id', i)} lacks {', '.join(missing)}")
        eid = str(e["id"])
        if eid in seen:
            raise LexiconError(f"entry id {eid} is used twice")
        seen.add(eid)
        bad = [(k, e[k]) for k, allowed in (("family", FAMILIES), ("kind", KINDS), ("position", POSITIONS),
                                           ("status", STATUSES), ("lang", LANGS)) if e[k] not in allowed]
        if bad:
            raise LexiconError(f"entry {eid}: {bad[0][0]}={bad[0][1]!r} is not allowed")
        if not isinstance(e["must_fire"], list) or len(e["must_fire"]) < 2:
            raise LexiconError(f"entry {eid}: must_fire needs at least 2 examples")
        if e["status"] == "retired":
            continue  # kept in the file, never matched
        ent = Entry(eid, e["family"], e["lang"], e["kind"], str(e["pattern"]), e["position"], e["status"],
                    e["must_fire"])
        if ent.kind == "regex":
            try:
                ent.rx = re.compile(ent.pattern)
            except re.error as exc:
                raise LexiconError(f"entry {eid}: bad regex: {exc}") from exc
        else:
            ent.pattern = normalise(ent.pattern).strip()
            ent.toks = tokens(ent.pattern)
            if not ent.toks:
                raise LexiconError(f"entry {eid}: the pattern has no token")
            if ent.kind in ("token", "stem") and len(ent.toks) != 1:
                raise LexiconError(f"entry {eid}: a {ent.kind} pattern is one token")
            if ent.kind == "stem":
                ent.pattern = ent.toks[0]
        entries.append(ent)
    return Lexicon(data["lexicon_version"], hashlib.sha256(raw).hexdigest(), entries)


# ============================================================
# The decision
# ============================================================


@dataclass
class Decision:
    exchange_id: str
    source: str
    thread_id: str
    focus_ids: list[str]
    context_ids: list[str]
    n_focus: int
    n_context: int
    n_chars: int
    langs: list[str]
    parent_present: bool
    flagged: bool
    process: bool
    mode: str
    audit_selected: bool
    rules: list[dict]
    sole_family: str | None
    fail_open: str | None
    rules_version: int
    lexicon_version: int | None
    lexicon_sha256: str | None
    elapsed_us: int


@dataclass
class Sieve:
    """What decide() reads: the mode, the audit sample, and the lexicon (None when invalid)."""
    mode: str = DEFAULT_MODE
    audit_salt: str = ""
    audit_rate: float = DEFAULT_AUDIT_RATE
    lexicon: Lexicon | None = None
    lexicon_problem: str | None = None


# English cues in code for the generic Russian first-person fallback: the endings
# -u, -yu, -us', -yus', -em, -im, -yom, -emsya, -imsya (spec section 3), as escapes.
_RU_FIRST_PERSON = re.compile(
    "^[" + CYR + "]{2,}(?:\u0443|\u044e|\u0443\u0441\u044c|\u044e\u0441\u044c|\u0435\u043c|\u0438\u043c"
    "|\u0435\u043c\u0441\u044f|\u0438\u043c\u0441\u044f)$")


def _family(rule: str) -> str:
    return rule.split(".", 1)[1][0] if rule.startswith("lex.") else rule


def audit_selected(exchange_id: str, salt: str, rate: float) -> bool:
    """Chosen by a hash of the id and a fixed salt, so it never depends on the rules."""
    h = int(hashlib.sha256(f"{salt}|{exchange_id}".encode("utf-8")).hexdigest()[:8], 16)
    return h / 0xFFFFFFFF < rate


def decide(ex: SieveExchange, sieve: Sieve) -> Decision:
    """Flag the exchange when any rule fires or any doubt arises; decide what S2 must do."""
    t0 = time.perf_counter()
    msgs = ex.messages
    focus = [m for m in msgs if m.zone == FOCUS]
    n_chars = sum(len(m.text) for m in msgs) + len(ex.subject)
    hits: list[dict] = []
    langs: list[str] = []
    fail: set[str] = set()
    lex = sieve.lexicon
    if lex is None:
        fail.add("lexicon_invalid")
    if n_chars > OVERSIZE_CHARS:
        fail.add("oversize")
    if not focus:
        fail.add("parse_error")
    scanned = lex is not None and "oversize" not in fail
    entries = lex.entries if lex is not None else []
    translit = lex.translit if lex is not None else []
    english = [e for e in entries if e.lang == "en"]

    def hit(rule: str, entry: str | None, zone: str, pos: int) -> None:
        h = {"rule": rule, "entry": entry, "zone": zone, "pos": pos}
        if h not in hits:
            hits.append(h)

    # per message: tokens, language, lexicon families present (for S1/S4), counting hits
    info = []
    for pos, m in enumerate(msgs):
        norm = normalise(QUOTED_META.sub(" ", m.text) if m.zone == QUOTED else m.text)
        toks = tokens(norm)
        fams: set[str] = set()
        if m.zone == FOCUS:
            if m.kind not in ("text", "calendar_response"):
                fail.add("unusual_format")
            if [t for t in toks if t not in _PLACEHOLDERS]:
                tag = lang_of(norm, toks, translit, english)
                langs.append(tag)
                if tag == "unknown":
                    fail.add("unknown_language")
            if m.reply_to is not None and not ex.parent_present:
                fail.add("parent_missing")
        if scanned:
            # quoted mail header lines never feed the date family (spec section 2)
            norm_d = normalise(QUOTED_HEADER.sub(" ", m.text)) if m.zone == QUOTED else norm
            toks_d = tokens(norm_d) if m.zone == QUOTED else toks
            for e in entries:
                n, t = (norm_d, toks_d) if e.family == "D" else (norm, toks)
                if e.matches(n, t):
                    fams.add(e.family)
                    if m.zone in COUNTING:
                        hit("lex." + e.family, e.id, m.zone, pos)
            if m.zone in COUNTING and any(_RU_FIRST_PERSON.match(tk) for tk in toks):
                fams.add("A")
                hit("A.ru.generic", None, m.zone, pos)
        info.append((m, toks, fams))

    if scanned:
        if ex.subject:
            norm_s = normalise(ex.subject)
            toks_s = tokens(norm_s)
            for e in entries:
                if e.matches(norm_s, toks_s):
                    hit("lex." + e.family, e.id, SUBJECT, -1)
        for pos, (m, toks, fams) in enumerate(info):
            if m.zone not in COUNTING:
                continue
            short = len(toks) <= SHORT_TOKENS
            earlier = [(e, ft) for e, _, ft in info[:pos] if e.author != m.author]
            if short and any(ft & {"E", "H"} for _, ft in earlier):
                hit("S1", None, m.zone, pos)
            if short and any(e.text.rstrip().endswith("?") for e, _ in earlier):
                hit("S2", None, m.zone, pos)
            if short and "D" in fams:
                hit("S3", None, m.zone, pos)
            if m.zone == FOCUS and any("H" in ft for _, ft in earlier):
                hit("S4", None, m.zone, pos)
            if m.kind == "calendar_response":
                hit("S5", None, m.zone, pos)
        if CALENDAR_SUBJECT.match(ex.subject.strip()):
            hit("S5", None, SUBJECT, -1)

    if focus and all(m.kind != "calendar_response" and not [t for t in toks if t not in _PLACEHOLDERS]
                     for m, toks, _ in info if m.zone == FOCUS):
        fail.add("no_text")
    if (focus and not any(m.zone != FOCUS for m in msgs)
            and any(len(toks) <= SHORT_TOKENS for m, toks, _ in info if m.zone == FOCUS)):
        fail.add("short_no_context")
    lexical = [h for h in hits if h["rule"] not in ("S1", "S2")]
    if not lexical and any(h["rule"] in ("S1", "S2") for h in hits):
        fail.add("short_after_request")

    fail_open = next((r for r in FAIL_OPEN_ORDER if r in fail), None)
    flagged = bool(hits) or fail_open is not None
    families = {_family(h["rule"]) for h in hits}
    selected = audit_selected(ex.exchange_id, sieve.audit_salt, sieve.audit_rate)
    process = sieve.mode != "skip" or flagged or selected
    return Decision(
        ex.exchange_id, ex.source, ex.thread_id, [m.id for m in focus],
        [m.id for m in msgs if m.zone != FOCUS], len(focus), len(msgs) - len(focus), n_chars,
        sorted(set(langs)), ex.parent_present, flagged, process, sieve.mode, selected, hits,
        next(iter(families)) if len(families) == 1 else None, fail_open, RULES_VERSION,
        lex.version if lex else None, lex.sha256 if lex else None,
        int((time.perf_counter() - t0) * 1_000_000))


def fail_open_decision(exchange_id: str, source: str, mode: str, reason: str,
                       lex: Lexicon | None) -> Decision:
    """The answer when decide() itself could not run: process, and say why."""
    return Decision(exchange_id, source, "", [], [], 0, 0, 0, [], True, True, True, mode, False, [],
                    None, reason, RULES_VERSION, lex.version if lex else None,
                    lex.sha256 if lex else None, 0)


# ============================================================
# Self-check: must_fire examples and the two regression sets
# ============================================================


def example_exchange(example, entry_id: str) -> SieveExchange:
    """A must_fire example: a string is one FOCUS message after a neutral context line;
    a mapping is a full exchange (see exchange_from_dict)."""
    if isinstance(example, dict):
        return exchange_from_dict({"id": entry_id, **example})
    return SieveExchange("synthetic", entry_id, "t", [
        SieveMessage("c0", "other", "-", CONTEXT), SieveMessage("f0", "self", str(example), FOCUS)])


def check_lexicon(lex: Lexicon, regression: list[Path]) -> list[str]:
    """Every problem found; empty when the lexicon may be used."""
    probe = Sieve(mode="shadow", lexicon=lex)
    problems = []
    for e in lex.entries:
        for i, ex in enumerate(e.must_fire):
            d = decide(example_exchange(ex, e.id), probe)
            if not any(h["entry"] == e.id for h in d.rules):
                problems.append(f"{e.id}: must_fire example {i + 1} does not fire it")
    for path in regression:
        for name, line, problem in regression_results(path, probe):
            if problem:
                problems.append(f"{path.name}:{line} {name}: {problem}")
    return problems


def regression_results(path: Path, sieve: Sieve):
    """(id, line number, problem or None) per regression line. A missing file is a problem."""
    if not path.is_file():
        yield path.name, 0, "the regression file is missing"
        return
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
            ex = exchange_from_dict({"id": row.get("id"), **row["exchange"]})
        except (ValueError, KeyError, TypeError) as exc:
            yield "?", n, f"unreadable line ({type(exc).__name__}: {exc})"
            continue
        d = decide(ex, sieve)
        fired = {h["rule"] for h in d.rules} | {h["entry"] for h in d.rules if h["entry"]}
        want = row.get("expect", "flag")
        if want == "flag":
            need = set(row.get("rules") or [])
            if row.get("fail_open"):
                yield row.get("id"), n, (None if d.fail_open == row["fail_open"] else
                                         f"expected fail_open {row['fail_open']}, got {d.fail_open}")
            elif not need:
                yield row.get("id"), n, "a flag line names no rule that must fire"
            elif not d.flagged:
                yield row.get("id"), n, "expected flag, the sieve would skip it"
            elif not need & fired:
                yield row.get("id"), n, f"flagged, but none of {sorted(need)} fired"
            else:
                yield row.get("id"), n, None
        elif want == "skip":
            if d.flagged:
                yield row.get("id"), n, f"expected skip, flagged by {sorted(fired) or d.fail_open}"
            else:
                yield row.get("id"), n, None
        else:
            yield row.get("id"), n, f"expect={want!r} is neither flag nor skip"
        absent = set(row.get("absent") or []) & fired
        if absent:
            yield row.get("id"), n, f"{sorted(absent)} fired and must not"


# ============================================================
# Files: configuration, lexicon, log
# ============================================================

CONFIG_FILE = "config.yaml"
LEXICON_FILE = "lexicon.yaml"
REGRESSION_FILES = ("regression-local.jsonl", "regression-shareable.jsonl")


def sieve_dir() -> Path:
    from scripts.utils.data_path import data_path
    return data_path("commitments") / "sieve"


def read_config(base: Path) -> dict:
    """The configuration, or {} when there is none (mode off). A broken file raises."""
    from scripts.utils import yamlio

    path = base / CONFIG_FILE
    if not path.is_file():
        return {}
    data = yamlio.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} does not hold a mapping")
    if data.get("mode") is False:
        data["mode"] = "off"  # YAML 1.1 reads a bare `mode: off` as the boolean false
    if data.get("mode", DEFAULT_MODE) not in MODES:
        raise ValueError(f"{path.name}: mode {data.get('mode')!r} is not one of {', '.join(MODES)}")
    return data


def validated_lexicon(base: Path) -> tuple[Lexicon | None, str | None]:
    """(lexicon, None) when it loads and passes its self-check over every must_fire example
    and both regression sets; (None, the problem) otherwise, so every decision fails open
    as lexicon_invalid. The one validation every reader of the lexicon for decisions uses."""
    try:
        lex = load_lexicon(base / LEXICON_FILE)
        problems = check_lexicon(lex, [base / f for f in REGRESSION_FILES])
    except Exception as exc:  # noqa: BLE001 - LexiconError, or decide() failing on its own examples
        problem = f"{type(exc).__name__}: {exc}"
        print(f"commitments-sieve: lexicon_invalid: {problem}", file=sys.stderr)
        return None, problem
    if problems:
        problem = f"{len(problems)} self-check failure(s), first: {problems[0]}"
        print(f"commitments-sieve: lexicon_invalid: {problem}", file=sys.stderr)
        return None, problem
    return lex, None


def load_sieve(base: Path | None = None) -> Sieve:
    """Mode, sample and lexicon. Raises only when the configuration itself is broken;
    a lexicon that cannot be used is recorded in the Sieve, never raised."""
    base = base or sieve_dir()
    cfg = read_config(base)
    s = Sieve(mode=cfg.get("mode", DEFAULT_MODE), audit_salt=str(cfg.get("audit_salt") or ""),
              audit_rate=float(cfg.get("audit_rate", DEFAULT_AUDIT_RATE)))
    if s.mode == "off":
        return s
    s.lexicon, s.lexicon_problem = validated_lexicon(base)
    return s


_LOADED: Sieve | None = None


def current() -> Sieve:
    """The sieve for this process, loaded once."""
    global _LOADED
    if _LOADED is None:
        _LOADED = load_sieve()
    return _LOADED


def record(d: Decision, origin: str) -> dict:
    out = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "run_id": RUN_ID,
           "origin": origin, **asdict(d)}
    return out


def append_record(d: Decision, origin: str, tz) -> None:
    """One line in today's log (local date). Raises OSError when it cannot be written."""
    from scripts.utils.data_path import data_write_dir

    log = data_write_dir("commitments") / "sieve" / "log"
    log.mkdir(parents=True, exist_ok=True)
    day = datetime.now(tz).date().isoformat()
    with open(log / f"{day}.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record(d, origin), ensure_ascii=False) + "\n")


def read_log(days: list[str]) -> list[dict]:
    out = []
    base = sieve_dir() / "log"
    for day in days:
        path = base / f"{day}.jsonl"
        if not path.is_file():
            continue
        for raw in path.read_text(encoding="utf-8").splitlines():
            if raw.strip():
                try:
                    out.append(json.loads(raw))
                except ValueError:
                    print(f"commitments-sieve: {path.name}: an unreadable line skipped", file=sys.stderr)
    return out


def distinct_exchanges(records: list[dict]) -> list[dict]:
    """One record per exchange and sieve version (exchange_id, rules_version, lexicon_sha256).

    The log is append-only, so a rerun or a retry of extract logs the same exchange again;
    every count over records goes through this first. The record kept for an exchange is an
    unflagged one when ANY of its records for that version is unflagged, so a miss is never
    hidden behind a flagged duplicate, and its ts is the exchange's first sighting."""
    out: dict[tuple, dict] = {}
    for r in records:
        k = (r["exchange_id"], r["rules_version"], r["lexicon_sha256"])
        have = out.get(k)
        if have is None:
            out[k] = r
            continue
        first = min(have["ts"], r["ts"])
        if have["flagged"] and not r["flagged"]:
            out[k] = r
        out[k] = dict(out[k], ts=first)
    return list(out.values())


def upper_bound(n: int) -> float | None:
    """Exact 95% upper bound on a rate with zero events in n trials (Clopper-Pearson)."""
    return None if n <= 0 else 1 - 0.05 ** (1 / n)


# ============================================================
# Command line: commitments.py sieve run | check | report | mode
# ============================================================


def add_parser(sub) -> None:
    """Register `sieve` and its four commands on commitments.py's sub-parsers."""
    sv = sub.add_parser("sieve", help="the commitment sieve (HOS-451): run, check, report, mode")
    ss = sv.add_subparsers(dest="sieve_cmd", required=True)
    rn = ss.add_parser("run", help="run the sieve alone over one day's exchanges, no model call")
    rn.add_argument("--date", required=True, help="YYYY-MM-DD, local time")
    rn.add_argument("--source", choices=("mail", "telegram", "mattermost"))
    rn.add_argument("--explain", action="store_true", help="each exchange id with the rules that fired")
    rn.add_argument("--json", action="store_true", help="one decision record per line")
    rn.add_argument("--no-log", action="store_true", help="write no decision record")
    ss.add_parser("check", help="the lexicon self-check and both regression sets; non-zero on failure")
    rp = ss.add_parser("report", help="the shadow-mode numbers for a day or an ISO week")
    g = rp.add_mutually_exclusive_group(required=True)
    g.add_argument("--date", help="YYYY-MM-DD")
    g.add_argument("--week", help="YYYY-Www, an ISO week")
    ss.add_parser("mode", help="the current mode and each exit-criterion point; changes nothing")


def _lang_key(d: dict) -> str:
    return "+".join(d.get("langs") or []) or "-"


def _counts(records: list[dict]) -> list[str]:
    """Seen, flagged, would-skip and fail-open, per source and language."""
    groups: dict[tuple[str, str], list[dict]] = {}
    for r in records:
        groups.setdefault((r["source"], _lang_key(r)), []).append(r)
    lines = []
    for (src, lang), rs in sorted(groups.items()):
        flagged = sum(r["flagged"] for r in rs)
        fo: dict[str, int] = {}
        for r in rs:
            if r["fail_open"]:
                fo[r["fail_open"]] = fo.get(r["fail_open"], 0) + 1
        fo_txt = ", ".join(f"{k} {v}" for k, v in sorted(fo.items())) or "none"
        lines.append(f"{src:<10} {lang:<12} seen {len(rs):>5}  flagged {flagged:>5}  "
                     f"would skip {len(rs) - flagged:>5}  fail-open: {fo_txt}")
    total = len(records)
    flagged = sum(r["flagged"] for r in records)
    share = f"{(total - flagged) / total:.1%}" if total else "-"
    lines.append(f"{'all':<10} {'':<12} seen {total:>5}  flagged {flagged:>5}  "
                 f"would skip {total - flagged:>5}  ({share} would skip)")
    return lines


def _local_day(day: str, tz) -> tuple[datetime, datetime]:
    from datetime import date, timedelta
    d = date.fromisoformat(day)
    start = datetime(d.year, d.month, d.day, tzinfo=tz)
    return start, start + timedelta(days=1)


def cmd_run(args, build_exchanges, tz) -> int:
    try:
        start, end = _local_day(args.date, tz)
    except ValueError:
        print(f"commitments: --date {args.date!r} is not YYYY-MM-DD", file=sys.stderr)
        return 2
    state = load_sieve()
    if state.mode == "off":
        # run reads the lexicon even when the seam is off, so a day can be tried before
        # shadow; validated exactly as load_sieve validates it for shadow and skip
        state.lexicon, state.lexicon_problem = validated_lexicon(sieve_dir())
    if state.lexicon is None:
        print(f"commitments: the sieve passes everything: {state.lexicon_problem}", file=sys.stderr)
    failed = False
    records = []
    for source in ([args.source] if args.source else ["mail", "telegram", "mattermost"]):
        try:
            exchanges, _ = build_exchanges(source, start, set(), tz)
        except Exception as exc:  # noqa: BLE001 - SourceError and its kin; the other sources still run
            print(f"commitments: {source}: {exc}", file=sys.stderr)
            failed = True
            continue
        for ex in sorted((e for e in exchanges if start <= e.at < end), key=lambda e: e.at):
            try:
                d = decide(from_s2(ex), state)
            except Exception as exc:  # noqa: BLE001 - the same fail-open the seam gives
                print(f"commitments: sieve error on {ex.message_key}: {type(exc).__name__}: {exc}",
                      file=sys.stderr)
                d = fail_open_decision(ex.message_key, ex.source, state.mode, "parse_error", state.lexicon)
            records.append(record(d, "run"))
            if not args.no_log:
                append_record(d, "run", tz)
    if args.json:
        for r in records:
            print(json.dumps(r, ensure_ascii=False))
    else:
        if args.explain:
            for r in records:
                fired = ", ".join(f"{h['rule']}{':' + h['entry'] if h['entry'] else ''}@{h['zone']}"
                                  for h in r["rules"]) or "-"
                print(f"{r['exchange_id']}  {'FLAG' if r['flagged'] else 'skip'}  {_lang_key(r):<8} "
                      f"fail_open={r['fail_open'] or '-'}  rules: {fired}")
        print(f"sieve {args.date}: mode {state.mode}, rules v{RULES_VERSION}, lexicon "
              f"v{state.lexicon.version if state.lexicon else '-'}, no model call"
              + ("" if not args.no_log else ", nothing logged"))
        for line in _counts(records):
            print(line)
    return 1 if failed else 0


def cmd_check(args) -> int:
    base = sieve_dir()
    try:
        cfg = read_config(base)
        print(f"config: mode {cfg.get('mode', DEFAULT_MODE)}"
              + ("" if cfg else f" (no {CONFIG_FILE}: the default)"))
    except Exception as exc:  # noqa: BLE001 - reported, exit 1
        print(f"config: BROKEN: {exc}")
        return 1
    try:
        lex = load_lexicon(base / LEXICON_FILE)
    except LexiconError as exc:
        print(f"lexicon: INVALID: {exc}")
        return 1
    examples = sum(len(e.must_fire) for e in lex.entries)
    print(f"lexicon: v{lex.version}, {len(lex.entries)} entries in use, {examples} must_fire examples, "
          f"sha256 {lex.sha256[:12]}")
    problems = check_lexicon(lex, [])
    probe = Sieve(mode="shadow", lexicon=lex)
    for name in REGRESSION_FILES:
        results = list(regression_results(base / name, probe))
        bad = [r for r in results if r[2]]
        problems += [f"{name}:{n} {i}: {p}" for i, n, p in bad]
        print(f"{name}: {len(results)} line(s), {len(bad)} failing")
    for p in problems:
        print(f"FAIL {p}")
    print("sieve check: " + ("PASS" if not problems else f"FAIL, {len(problems)} problem(s)"))
    return 0 if not problems else 1


def _days_of_week(week: str) -> list[str]:
    from datetime import date, timedelta
    y, w = week.split("-W")
    monday = date.fromisocalendar(int(y), int(w), 1)
    return [(monday + timedelta(days=i)).isoformat() for i in range(7)]


def _register_sets(connect_readonly) -> tuple[set[str], set[str]] | None:
    """(positive message keys, candidate message keys) from S2's register, or None."""
    conn = connect_readonly()
    if conn is None:
        return None
    with conn:
        pos: set[str] = set()
        for r in conn.execute("SELECT source_links FROM entries"):
            pos.update(json.loads(r["source_links"]))
        pos.update(r["message_key"] for r in conn.execute("SELECT message_key FROM review WHERE state='kept'"))
        cand = set(pos)
        cand.update(r["message_key"] for r in conn.execute("SELECT message_key FROM drops"))
        cand.update(r["message_key"] for r in conn.execute("SELECT message_key FROM review"))
    conn.close()
    return pos, cand


def _bound_line(label: str, n: int, misses: int) -> str:
    ub = upper_bound(n) if misses == 0 else None
    return (f"{label}: {n} positive exchange(s), {misses} miss(es)"
            + (f", 95% upper bound {ub:.2%}" if ub is not None else ""))


def cmd_report(args, connect_readonly) -> int:
    try:
        days = [args.date] if args.date else _days_of_week(args.week)
        for d in days:
            datetime.fromisoformat(d)
    except ValueError:
        print("commitments: --date is YYYY-MM-DD and --week is YYYY-Www", file=sys.stderr)
        return 2
    allrec = read_log(days)
    logged = [r for r in allrec if r.get("origin") == "extract"]
    recs = distinct_exchanges(logged)
    print(f"sieve report {args.date or args.week}: {len(recs)} distinct exchange(s) from extract, "
          f"{len(logged)} record(s) ({len(allrec) - len(logged)} from `sieve run` left out)")
    if not recs:
        return 0
    for line in _counts(recs):
        print(line)
    versions = sorted({(r["rules_version"], r["lexicon_version"], (r["lexicon_sha256"] or "-")[:12])
                       for r in recs}, key=str)
    print(f"sieve version(s): {', '.join(f'rules v{a} lexicon v{b} {c}' for a, b, c in versions)}"
          + ("  (changed during the period)" if len(versions) > 1 else ""))
    sets = _register_sets(connect_readonly)
    if sets is None:
        print("register: none yet, so positives, misses and suspects cannot be counted")
    else:
        pos, cand = sets
        positives = [r for r in recs if r["exchange_id"] in pos]
        misses = [r for r in positives if not r["flagged"]]
        suspects = [r for r in recs if not r["flagged"] and r["exchange_id"] in cand]
        print(_bound_line("visible part", len(positives), len(misses)))
        for r in misses:
            print(f"  MISS {r['exchange_id']} ({r['source']}, {_lang_key(r)})")
        print(f"suspects (would skip, WIDE found a candidate): {len(suspects)}")
        for r in suspects:
            print(f"  suspect {r['exchange_id']}")
        sole: dict[str, list[int]] = {}
        for r in recs:
            if r["sole_family"]:
                c = sole.setdefault(r["sole_family"], [0, 0])
                c[0] += 1
                c[1] += r["exchange_id"] in pos
        for fam, (n, held) in sorted(sole.items()):
            print(f"only {fam} fired: {n} exchange(s), {held} held a commitment")
    print("hidden part: 0 would-skip exchanges read (`sieve audit` is not built yet)")
    print("time: S2 records no pipeline seconds per exchange, so the saving is not measured yet")
    return 0


def _all_records() -> list[dict]:
    base = sieve_dir() / "log"
    days = sorted(p.stem for p in base.glob("*.jsonl")) if base.is_dir() else []
    return [r for r in read_log(days) if r.get("origin") == "extract"]


def cmd_mode(args, connect_readonly) -> int:
    try:
        cfg = read_config(sieve_dir())
    except Exception as exc:  # noqa: BLE001 - reported, exit 1
        print(f"mode: unknown, the configuration is broken: {exc}")
        return 1
    mode = cfg.get("mode", DEFAULT_MODE)
    print(f"mode: {mode}" + ("" if cfg else " (nothing configured)"))
    import io
    from contextlib import redirect_stdout
    quiet = io.StringIO()
    with redirect_stdout(quiet):
        ok = cmd_check(args) == 0
    print(f"1. sieve check passes: {'yes' if ok else 'NO'}" + ("" if ok else f"\n{quiet.getvalue().rstrip()}"))
    print("2. fresh test set without a miss: not met (the test set of spec section 6 is not built)")
    lex = None
    try:
        lex = load_lexicon(sieve_dir() / LEXICON_FILE)
    except LexiconError as exc:
        print(f"   (no usable lexicon, so no version to count records against: {exc})")
    recs = distinct_exchanges([r for r in _all_records() if lex and r["lexicon_sha256"] == lex.sha256
                               and r["rules_version"] == RULES_VERSION])
    sets = _register_sets(connect_readonly)
    if sets is None:
        print("3. 300 positives, zero misses: not met (no register yet)")
    else:
        positives = [r for r in recs if r["exchange_id"] in sets[0]]
        misses = sum(not r["flagged"] for r in positives)
        met = len(positives) >= 300 and misses == 0
        print(f"3. 300 positives, zero misses: {'met' if met else 'not met'} "
              f"({_bound_line('this version', len(positives), misses)})")
    print("4. would-skip reads bound the hidden part to 2%: not met (0 read; `sieve audit` is not built)")
    days = sorted({r["ts"][:10] for r in recs})
    sources = sorted({r["source"] for r in recs})
    langs = sorted({lang for r in recs for lang in r["langs"]})
    met5 = len(days) >= 28 and set(sources) >= {"mail", "telegram", "mattermost"} and {"ru", "en"} <= set(langs)
    print(f"5. 28 days, every source, both languages: {'met' if met5 else 'not met'} ({len(days)} day(s); "
          f"sources {', '.join(sources) or 'none'}; languages {', '.join(langs) or 'none'})")
    print("6. measured saving of 20% or more: not met (S2 records no pipeline seconds per exchange)")
    print("7. the operator's word: not recorded here; the switch is the `mode` value HELM sets on his word")
    return 0


def cli(args, build_exchanges, connect_readonly, tz) -> int:
    if args.sieve_cmd == "run":
        return cmd_run(args, build_exchanges, tz)
    if args.sieve_cmd == "check":
        return cmd_check(args)
    if args.sieve_cmd == "report":
        return cmd_report(args, connect_readonly)
    return cmd_mode(args, connect_readonly)
