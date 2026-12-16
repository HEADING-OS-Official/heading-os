"""The anonymiser of the commitment sieve (HOS-455; sieve spec section 6).

Turns one S2 exchange (`scripts/commitments.py`) into a copy a remote model could
later read: names, e-mail addresses, phone numbers, URLs, organisations,
products, amounts and identifiers become typed placeholders (PERSON_1, ORG_2,
...), the same within one exchange; dates move by a whole number of weeks per
exchange, so weekdays and clock times survive; a token or phrase the sieve
lexicon matches is never replaced. Nothing here sends anything anywhere: the
only model is the LOCAL one, through the `submit` callable the caller passes
(the inference queue in the CLI, a fake in a harness).

Three checks decide whether a copy is `sendable`; otherwise it is `blocked`
with reason codes, never dropped:

    a. known_name        the private-records denylist finds nothing in the copy
       harvest_degraded  (the denylist could not be built: every copy blocks)
    b. model_name        the local model, asked twice, finds no name the second time
       model_unchecked   (no answer, a refusal, a malformed answer, or --no-model)
    c. sieve_diff        the sieve decides the original and the copy alike
       lexicon_invalid   (no usable lexicon: every copy blocks, c is not run)
    residual_pattern     a gap no detector closes safely: a literal placeholder already in the
                         input, an ambiguous or too-short inflected name (HOS-457)

Storage. The copies are tracked, in the private data repository, under the
registry name `commitments`, one file per local day: anon/YYYY-MM-DD.jsonl. The
secret and the mapping back to the originals stay on the machine, in
`runtime:commitments-anon/state`, which the data repository's .gitignore keeps
out of git: `anon-secret.bin` (32 random bytes, 0600) and
`anon-map-YYYY-MM-DD.json` (0600). A copy file names no original and no shift.

    commitments.py anon run --date YYYY-MM-DD [--source S] [--dry-run] [--no-model]
    commitments.py anon sample N (--date D | --since D --until D) [--seed S]

There is no send command, by design (HELM brief, 2026-11-29).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import random
import re
import secrets
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from email.utils import getaddresses
from pathlib import Path

from scripts.utils import commitments_sieve as cs

ANON_VERSION = 1
TYPES = ("PERSON", "ORG", "PRODUCT", "EMAIL", "PHONE", "URL", "AMOUNT", "ID")
REASONS = ("known_name", "harvest_degraded", "model_name", "model_unchecked", "lexicon_invalid", "sieve_diff",
           "residual_pattern")
KEY_FILE = "anon-secret.bin"
GUARD_MARK = "content-guard: ok"
NAMES_PROMPT = Path(__file__).resolve().parent.parent / "prompts" / "commitments-anon-names.txt"
NAMES_MAX_TOKENS = 1024
NAMES_SCHEMA = {"type": "json_schema", "json_schema": {"name": "names", "strict": True, "schema": {
    "type": "object", "additionalProperties": False, "required": ["names"],
    "properties": {"names": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["text", "type"],
        "properties": {"text": {"type": "string"},
                       "type": {"type": "string", "enum": ["PERSON", "ORG", "PRODUCT"]}}}}}}}}
PLACEHOLDER = re.compile(r"\b(?:" + "|".join(TYPES) + r")_\d+\b")

# ============================================================
# Detectors (order fixed by the HELM brief, item 2)
# ============================================================

EN_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september",
             "october", "november", "december")
EN_ABBR = {m[:3]: i + 1 for i, m in enumerate(EN_MONTHS)} | {"sept": 9}
EN_FULL = {m: i + 1 for i, m in enumerate(EN_MONTHS)}
# The Russian month names in the genitive ("29 of November"), January to December, as escapes
# (engine code is English, M054), like the sieve's own Russian cues.
RU_GEN = ("\u044f\u043d\u0432\u0430\u0440\u044f", "\u0444\u0435\u0432\u0440\u0430\u043b\u044f",
          "\u043c\u0430\u0440\u0442\u0430", "\u0430\u043f\u0440\u0435\u043b\u044f", "\u043c\u0430\u044f",
          "\u0438\u044e\u043d\u044f", "\u0438\u044e\u043b\u044f", "\u0430\u0432\u0433\u0443\u0441\u0442\u0430",
          "\u0441\u0435\u043d\u0442\u044f\u0431\u0440\u044f", "\u043e\u043a\u0442\u044f\u0431\u0440\u044f",
          "\u043d\u043e\u044f\u0431\u0440\u044f", "\u0434\u0435\u043a\u0430\u0431\u0440\u044f")
_EN_MON = "|".join(sorted(list(EN_FULL) + list(EN_ABBR), key=len, reverse=True))
_RU_MON = "|".join(RU_GEN)
# A numeric date form never starts or ends inside a longer numeric token: an IP address,
# a version, a dotted phone number, a time, an amount (HELM branch review round 1, 2026-11-29:
# "2.1" of "192.0.2.1" was shifted as a date before the IP detector could claim the address).
_NL = r"(?<![\d.,/:])"
_NR = r"(?![.,/:]?\d)"

DATE_RX = re.compile(
    r"(?P<iso>" + _NL + r"(?P<iy>\d{4})-(?P<im>\d{2})-(?P<id>\d{2})" + _NR + r")"
    r"|(?P<dmy>" + _NL + r"(?P<dd>\d{1,2})(?P<sep>[./])(?P<dm>\d{1,2})(?P=sep)(?P<dy>\d{4})" + _NR + r")"
    r"|(?P<dm2>" + _NL + r"(?P<d2>\d{1,2})\.(?P<m2>\d{1,2})" + _NR + r")"
    r"|(?P<edm>" + _NL + r"\b(?P<ed>\d{1,2})(?:st|nd|rd|th)?\s+(?P<emn>" + _EN_MON + r")\.?(?:,?\s+(?P<ey>\d{4}))?\b)"
    r"|(?P<emd>\b(?P<emn2>" + _EN_MON + r")\.?\s+(?P<ed2>\d{1,2})(?:st|nd|rd|th)?\b" + _NR
    + r"(?:,?\s+(?P<ey2>\d{4})\b)?)"
    r"|(?P<rdm>" + _NL + r"(?<![\w])(?P<rd>\d{1,2})\s+(?P<rmn>" + _RU_MON + r")(?![\w])(?:\s+(?P<ry>\d{4}))?)",
    re.I)

_NUM = r"\d{1,3}(?:[ ,.]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?"
# thousand and million (Russian abbreviations); rouble, roubles and dirham (Russian words)
_MULT = r"(?:\s?(?:k|m|bn|\u0442\u044b\u0441|\u043c\u043b\u043d)\.?)?"
# every currency token of the brief, one list, valid before AND after the number
_CUR = (r"\$|\u20ac|\u00a3|\u20bd|USD|EUR|GBP|AED|RUB|\u0440\u0443\u0431\u043b\u0435\u0439|\u0440\u0443\u0431\.?"
        r"|\u0434\u0438\u0440\u0445\u0430\u043c|dirham")
AMOUNT_RX = re.compile(
    rf"(?:(?<![\w])(?:{_CUR})\s?(?:{_NUM}){_MULT}(?![\w.,]?\d))"
    rf"|(?:(?<![\w.,])(?:{_NUM}){_MULT}\s?(?:{_CUR})(?![\w]))", re.I)
_MONEY_BEFORE = re.compile(rf"(?:^|(?<![\w]))(?:{_CUR})\s?$", re.I)
_MONEY_AFTER = re.compile(rf"^{_MULT}\s?(?:{_CUR})(?![\w])", re.I)
# an IBAN written in groups ("DE89 3704 0044 0532 0130 00"); the extractor's pattern (ctx.iban)
# reads only the unspaced form. A group ends where its token ends (never the head of "INV-0994",
# "2026-12-15" or "29.11.2026"), and after the bank-code group every group holds a digit, so a
# word or a currency code after the IBAN is not taken in.
_IBAN_END = r"(?![A-Za-z0-9-]|[.,:/]\d)"
# a raw number right after a claim with the rest of its token, and the part of a token glued
# after a claim (_claims; the same before a claim is walked back by _claims.back)
_NUM_AFTER = re.compile(r"\s?(\d[\w.,-]*)")
_TOKEN_HEAD = re.compile(r"(?:[\w-]|[.,](?=\d))+")   # ".162" after "5.49.146.80" too
_EMAIL_TAIL = re.compile(r"(?:[\w@%+-]|\.(?=[\w@%+-]))*")
_EMAIL_LOCAL = frozenset("_.!#$%&'*+/=?^`{|}~-")      # an address's local part, besides letters and digits
# Any letter case ("de89 3704 ..."), the first group glued to the check digits ("DE893704 0044
# ...") or not, and the unspaced form in any case, which ctx.iban reads in capitals only
# (HOS-457 item 7).
IBAN_SPACED_RX = re.compile(r"\b[A-Z]{2}\d{2} ?[A-Z0-9]{1,4}" + _IBAN_END
                            + r"(?: (?=[A-Z]*\d)[A-Z0-9]{1,4}" + _IBAN_END + r")+"
                            + r"|\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b", re.I)
# The anonymiser's own phone pattern (HOS-457 item 1): the sieve's _PHONE stays as it is, because
# it drives the sieve's shadow-mode decisions. Two widenings: a letter may stand right before the
# number ("Kestrel Mills1234 5678 9012"; a digit, "_" or ":" still may not), and a country code
# may be followed by a dot ("+971.50 123 4567"). _is_phone still asks for nine digits.
ANON_PHONE_RX = re.compile(r"(?<![\d_:])(?:\+\d{1,3}\.(?=\d)|\+)?\d[\d ()-]{7,}\d(?!\w)")
# an identifier's tail: its own characters, and a dot, comma or slash before a digit, so a date
# glued to letters goes with them ("ACME14/12/2067", "ACME14.12.2067"; HOS-457 item 6)
_IDENT_TAIL = re.compile(r"(?:[\w-]|[.,/](?=\d))+")
# Russian case endings, Latin and Cyrillic, longest first: a known name followed by exactly one
# of them is the same name (HOS-457 item 2). A closed list, never a fuzzy stem.
_RU_ENDINGS = ("ymi", "imi", "ykh", "ikh", "om", "em", "oy", "ey", "ym", "im", "a", "u", "y", "e", "i",
               "\u044b\u043c\u0438", "\u0438\u043c\u0438", "\u043e\u043c", "\u0435\u043c",
               "\u043e\u0439", "\u0435\u0439", "\u044b\u043c", "\u0438\u043c", "\u044b\u0445",
               "\u0438\u0445", "\u0430", "\u0443", "\u044b", "\u0435", "\u0438")
_ENDS_OPT = "(?:" + "|".join(sorted(_RU_ENDINGS, key=len, reverse=True)) + ")?"
# order, ticket and account numbers: 6+ characters mixing digits with letters or dashes
IDENT_RX = re.compile(r"(?<![\w-])(?=[\w-]*\d)(?=[\w-]*[A-Za-z\u0400-\u04ff-])[\w-]{6,}(?![\w-])")


@dataclass
class Span:
    text: str
    frozen: bool = False      # replaced, shifted or lexicon-protected: no later detector touches it


@dataclass
class Copy:
    """One anonymised exchange and everything the checks and the mapping need."""
    exchange_id: str
    copy_id: str
    source: str
    shift_weeks: int
    subject: str
    messages: list[dict]
    counts: dict
    placeholders: dict          # placeholder -> original
    reasons: list[str] = field(default_factory=list)
    surviving: list[str] = field(default_factory=list)
    diff: dict | None = None

    def record(self, lexicon_sha: str | None) -> dict:
        return {"copy_id": self.copy_id, "source": self.source,
                "status": "blocked" if self.reasons else "sendable", "reasons": sorted(set(self.reasons)),
                "counts": self.counts, "subject": self.subject, "messages": self.messages,
                "anonymiser_version": ANON_VERSION, "lexicon_sha256": lexicon_sha}

    def map_entry(self) -> dict:
        out = {"exchange_id": self.exchange_id, "shift_weeks": self.shift_weeks,
               "placeholders": self.placeholders}
        if self.reasons:
            out["surviving_names"] = sorted(set(self.surviving))
            out["sieve_diff"] = self.diff
        return out


@dataclass
class Context:
    """What every exchange of one run shares. Built by `make_context`."""
    secret: bytes
    denylist: object                       # content_denylist.Denylist
    known: dict                            # lowercased name -> type, from the denylist and the operator
    sieve: cs.Sieve
    iban: re.Pattern                       # SECRET's IBAN entry in scripts/commitments.py
    body: object                           # commitments._body
    model: str
    timeout_s: float


# ============================================================
# Keys: the shift and the copy id
# ============================================================

def _digest(secret: bytes, exchange_id: str) -> bytes:
    return hmac.new(secret, exchange_id.encode("utf-8"), hashlib.sha256).digest()


def copy_id(secret: bytes, exchange_id: str) -> str:
    return _digest(secret, exchange_id).hex()[:16]


def shift_weeks(secret: bytes, exchange_id: str) -> int:
    """-26..-1 or +1..+26, from bytes the copy id does not show."""
    n = int.from_bytes(_digest(secret, exchange_id)[16:24], "big") % 52
    return n - 26 if n < 26 else n - 25


def load_secret(state: Path | None, create: bool) -> bytes:
    """The machine's secret; created 0600 only when absent and `create`. A dry run gets a
    throwaway one when none exists, so it writes nothing."""
    if state is not None:
        path = state / KEY_FILE
        if path.is_file():
            raw = path.read_bytes()
            if len(raw) != 32:
                raise ValueError(f"{KEY_FILE} holds {len(raw)} bytes, not 32")
            return raw
        if create:
            raw = secrets.token_bytes(32)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
            return raw
    return secrets.token_bytes(32)


# ============================================================
# Dates
# ============================================================

def _case_like(word: str, model: str) -> str:
    if model.isupper():
        return word.upper()
    if model[:1].isupper():
        return word[:1].upper() + word[1:]
    return word


def _width(n: int, like: str) -> str:
    return str(n).zfill(len(like)) if len(like) == 2 else str(n)


def shift_date(m: re.Match, weeks: int, year: int) -> str | None:
    """The match moved by `weeks`, in its own form; None when it is not a valid date."""
    g = m.groupdict()
    delta = timedelta(weeks=weeks)
    try:
        if g["iso"]:
            d = date(int(g["iy"]), int(g["im"]), int(g["id"])) + delta
            return d.isoformat()
        if g["dmy"]:
            d = date(int(g["dy"]), int(g["dm"]), int(g["dd"])) + delta
            return f"{_width(d.day, g['dd'])}{g['sep']}{_width(d.month, g['dm'])}{g['sep']}{d.year}"
        if g["dm2"]:
            d = date(year, int(g["m2"]), int(g["d2"])) + delta
            return f"{_width(d.day, g['d2'])}.{_width(d.month, g['m2'])}"
        if g["edm"] or g["emd"]:
            day, mon, yr = (g["ed"], g["emn"], g["ey"]) if g["edm"] else (g["ed2"], g["emn2"], g["ey2"])
            low = mon.lower()
            month = EN_FULL.get(low) or EN_ABBR[low]
            d = date(int(yr) if yr else year, month, int(day)) + delta
            name = EN_MONTHS[d.month - 1] if low in EN_FULL else ("sept" if low == "sept" and d.month == 9
                                                                   else EN_MONTHS[d.month - 1][:3])
            name = _case_like(name, mon)
            text = m.group(0)
            out = text.replace(mon, name, 1)
            out = re.sub(r"\d{4}", str(d.year), out, count=1) if yr else out
            # the day: the first 1-2 digit run that is not the year
            return re.sub(r"(?<!\d)\d{1,2}(?!\d)", str(d.day), out, count=1)
        if g["rdm"]:
            month = RU_GEN.index(g["rmn"].lower()) + 1
            d = date(int(g["ry"]) if g["ry"] else year, month, int(g["rd"])) + delta
            out = f"{d.day} {_case_like(RU_GEN[d.month - 1], g['rmn'])}"
            return out + (f" {d.year}" if g["ry"] else "")
    except (ValueError, KeyError):
        return None
    return None


def _strict_form(m: re.Match) -> bool:
    """A form that can only be a date: an invalid one counts as date_unparsed. A bare DD.MM
    that is not a valid date is a clock time or a number, not an unparsed date."""
    return not m.group("dm2")


# ============================================================
# The lexicon guard
# ============================================================

_WORD = re.compile(r"[^\W_]+")


def protected_spans(text: str, lex, exact: bool = False) -> list:
    """Character spans of `text` a token, stem or phrase entry of the lexicon matches. With
    `exact`, each span is (start, end, is_exact): True only when the span's own text, casefolded,
    equals the entry's pattern exactly (words joined by one space); a stem the word only starts
    with, a hit edit distance 1 allows, or one only normalisation makes equal is False (HOS-457
    item 4, HELM branch review).

    Regex entries (times, durations, date shapes) are not word cues: the detectors
    that could touch them are dates (shifted in form) and amounts, and check c
    catches any decision they change (stated in the HOS-455 closing note)."""
    if lex is None:
        return []
    words = [(m.start(), m.end(), cs._REPEAT.sub(r"\1", m.group(0).lower().replace("\u0451", "\u0435")))
             for m in _WORD.finditer(text)]
    toks = [w for _, _, w in words]
    out = []

    def ok(w: str, pat: str) -> bool:
        # a word glued to digits ("met2026", "met12345678") is protected only when the entry's
        # own pattern has a digit: otherwise the guard would freeze a real year or account number
        return not any(c.isdigit() for c in w) or any(c.isdigit() for c in pat)

    def same(s: int, t: int, pat: str) -> bool:
        # the span's own text, casefolded, with its inner spaces as one: never the normalised word
        return " ".join(text[s:t].split()).casefold() == pat

    for e in lex.entries:
        if e.kind == "regex":
            continue
        if e.kind == "stem":
            out += [(s, t, same(s, t, e.pattern)) for s, t, w in words
                    if ok(w, e.pattern) and cs.stem_match(w, e.pattern)]
        elif len(e.toks) == 1:
            out += [(s, t, same(s, t, e.toks[0])) for s, t, w in words if ok(w, e.toks[0]) and cs.tok_match(w, e.toks[0])]
        else:
            n = len(e.toks)
            for i in range(len(toks) - n + 1):
                if all(ok(toks[i + k], e.toks[k]) and cs.tok_match(toks[i + k], e.toks[k]) for k in range(n)):
                    out.append((words[i][0], words[i + n - 1][1],
                                same(words[i][0], words[i + n - 1][1], " ".join(e.toks))))
    return out if exact else [(s, t) for s, t, _ in out]


# ============================================================
# One exchange
# ============================================================

def _alias_rx(alias: str, unbounded: bool = False) -> str:
    """One name as a pattern. A Latin name takes the denylist scanner's own boundaries
    (content_denylist: alnum and underscore only), so "Name" glued to a Russian case
    ending is replaced as the scanner would find it; any other script takes word
    boundaries. Inner spaces widen to a whitespace run, so a wrapped name still matches.
    A digit may stand right before or after a name, in any script ("2020-01-01Vexo 4471",
    "Kestrel Mills2026-12-01"), the safe direction: the name is still found, and no claim
    or identifier takes half of it; a name ending in a digit still needs a non-digit after
    it (security review, 2026-11-29). `unbounded` drops both edges, only to find a name a
    claim or an identifier is glued to (_claims, _idents)."""
    if unbounded:
        return "(?:" + r"\s+".join(re.escape(w) for w in alias.split()) + ")"
    # Each word may carry one Russian case ending (HOS-457 item 2; _Anon._name resolves it), and
    # a letter may follow the name where the case turns from lower to upper, a name glued
    # straight to the next word ("Talia WexmoorEUR 1250.00", HOS-457 item 3); the case test is
    # case-sensitive inside the case-insensitive pattern.
    body = r"\s+".join(re.escape(w) + _ENDS_OPT for w in alias.split())
    glued = "(?-i:(?<=[a-z\u0430-\u044f\u0451])(?=[A-Z\u0410-\u042f\u0401]))"
    if re.match(r"[A-Za-z0-9_]", alias):
        return rf"(?<![A-Za-z_])(?:{body})(?:(?![A-Za-z_]|(?<=\d)\d)|{glued})"
    return rf"(?<![^\W\d])(?:{body})(?:(?![^\W\d]|(?<=\d)\d)|{glued})"


class _Anon:
    """Placeholders for one exchange: one per entity, numbered by first appearance."""

    def __init__(self, ctx: Context, year: int, weeks: int,
                 names: dict[str, tuple[str, str]]):
        self.ctx, self.year, self.weeks = ctx, year, weeks
        self.names = names                 # lowercased alias -> (type, entity key)
        self.by_key: dict[tuple[str, str], str] = {}
        self.originals: dict[str, str] = {}
        self.counts = dict.fromkeys(TYPES, 0) | {"date_unparsed": 0}
        # aliases by casefold: re.I folds some letters .lower() does not ("\u017f" is "s")
        self.folded = {k.casefold(): k for k in names}
        self.residual = False              # a gap closed only by blocking the copy (residual_pattern)
        lex = ctx.sieve.lexicon
        self.lex = lex
        alts = sorted(names, key=len, reverse=True)
        self.name_rx = re.compile("|".join(_alias_rx(a) for a in alts), re.I) if alts else None
        # the same names with no edges, only to find one a link, an address or an identifier
        # is glued to ("Kestrel Millsodo@...", "Kestrel Mills_2026-12-01"); see _claims, _idents
        self.name_any_rx = re.compile("|".join(_alias_rx(a, unbounded=True) for a in alts), re.I) if alts else None

    def ph(self, typ: str, key: str, original: str) -> str:
        k = (typ, key.casefold())
        if k not in self.by_key:
            self.counts[typ] += 1
            p = f"{typ}_{self.counts[typ]}"
            self.by_key[k] = p
            self.originals[p] = original
        return self.by_key[k]

    @staticmethod
    def _apply(spans: list[Span], rx: re.Pattern, repl) -> list[Span]:
        out: list[Span] = []
        for sp in spans:
            if sp.frozen:
                out.append(sp)
                continue
            pos = 0
            for m in rx.finditer(sp.text):
                new = repl(m)
                if new is None:
                    continue
                if m.start() > pos:
                    out.append(Span(sp.text[pos:m.start()]))
                out.append(Span(new, True))
                pos = m.end()
            if pos < len(sp.text):
                out.append(Span(sp.text[pos:]))
        return out

    def _claims(self, text: str) -> list[Span]:
        """The structured spans and the dates of `text`, as spans (HELM branch review round 2
        and its security review, 2026-11-29).

        Every detector finds its matches in the ORIGINAL text, nothing replaced yet. Matches
        that overlap, of any detectors, are merged into ONE claim over their union, which gets
        the placeholder of its highest-ranked member: no detector can cut another's match, so
        no part of one is ever left raw, whatever the boundaries of either (an e-mail address
        holding "12.05", a phone eating the day of a date, an IBAN running into an amount).
        A date shifts only when nothing overlaps it; inside a claim it is redacted with it."""
        types = ("URL", "EMAIL", "ID", "ID", "PHONE", "ID", "AMOUNT")
        dets = (cs._URL, cs._EMAIL, self.ctx.iban, IBAN_SPACED_RX, ANON_PHONE_RX, cs._IP, AMOUNT_RX)
        found: list[tuple[int, int, int, re.Match]] = []     # start, end, rank, match

        def every(rx, seg):
            # overlapping matches too: "00 EUR" and "EUR 1250.00" are both amounts, and finditer
            # would drop the second one, leaving its digits raw
            pos = 0
            while (m := rx.search(seg, pos)) is not None:
                yield m
                pos = m.start() + 1

        # links and addresses first, over the whole text. They cut it into segments, and the
        # other detectors and the dates search each segment as its own string, so a phone or a
        # number glued to a link ends at the link's edge ("+813 45 547 6260https://...").
        edges: list[tuple[int, int]] = []
        for rank in (0, 1):
            # without overlaps: a second link match from "www." inside a link would merge with
            # it and skip _url (its kept video host and its tail punctuation)
            for m in dets[rank].finditer(text):
                # an address's glued edges: on over the address characters glued to its end, so a
                # date inside its domain cannot end it early and leave a second address's domain
                # raw ("lena@corp.example12.05odo@vexo.example"; a sentence's final dot stays
                # out), and back over the characters a local part may hold that the address
                # pattern does not ("john.o'neil@..."). They join the claim only after every
                # detector has searched the original text, so a phone, an amount or a date glued
                # to the address is found whole first and merges with it ("...example+EUR 151")
                if rank == 1:
                    end = _EMAIL_TAIL.match(text, m.end()).end()
                    start = m.start()
                    while start > 0 and (text[start - 1].isalnum() or text[start - 1] in _EMAIL_LOCAL):
                        start -= 1
                    edges += [(a, b) for a, b in ((start, m.start()), (m.end(), end)) if b > a]
                    # a date or a phone starting inside the domain's last label runs past the
                    # address ("lena@corp.example-16/12/2026"): the rest of it joins the claim
                    last = m.start() + m.group(0).rfind(".") + 1
                    for k in range(last, m.end()):
                        if text[k].isdigit() and not text[k - 1].isdigit():
                            for x in (DATE_RX.match(text[k:]), ANON_PHONE_RX.match(text[k:])):
                                if x is not None and k + x.end() > m.end():
                                    edges.append((m.end(), k + x.end()))
                found.append((m.start(), m.end(), rank, m))
        # an address can start inside a phone glued before it ("...4567-lena@...", the address
        # pattern's own local part taking "4567-"), leaving the phone's head too short to read
        # as one in the gap: a phone ending inside the address's local part joins its claim
        for s0, _, _, m0 in [f for f in found if f[2] == 1]:
            at = m0.group(0).index("@") + m0.start()
            w = s0
            while w > 0 and s0 - w < 40 and (text[w - 1].isdigit() or text[w - 1] in " ()+-"):
                w -= 1
            hit = next((pm for k in range(at, s0, -1) if text[k - 1].isdigit()
                        for pm in ANON_PHONE_RX.finditer(text, w, k) if pm.end() == k and self._is_phone(pm)), None)
            if hit is not None:
                found.append((hit.start(), hit.end(), 4, hit))
        def gaps():
            out_, pos_ = [], 0
            for s_, e_, _, _ in sorted(found, key=lambda f: f[0]):
                if s_ > pos_:
                    out_.append((pos_, s_))
                pos_ = max(pos_, e_)
            if pos_ < len(text):
                out_.append((pos_, len(text)))
            return out_

        dates = {}
        unparsed: set[int] = set()      # offsets of invalid dates, counted once below
        date_r, abs_r, name_r = len(dets), len(dets) + 1, len(dets) + 2
        # Each claim is also an edge, as it was when detectors ran one after another: the raw
        # gaps between claims are searched again, each as its own string, until a pass adds
        # nothing ("…1807$ 0371.40": the amount's "$" needs a non-word character before it).
        for _ in range(8):
            before = len(found)
            for lo, hi in gaps():
                seg = text[lo:hi]
                for rank in range(2, len(dets)):
                    rx = dets[rank]
                    # overlapping matches only for amounts, whose two forms can share a currency
                    # token; for the rest the greedy match already spans the union (and an
                    # overlapping search over a long digit run is quadratic)
                    for m in (every(rx, seg) if rx is AMOUNT_RX else rx.finditer(seg)):
                        if rx is ANON_PHONE_RX and not self._is_phone(m):
                            continue
                        if rx is IBAN_SPACED_RX and sum(c.isalnum() for c in m.group(0)) < 12:
                            continue
                        found.append((lo + m.start(), lo + m.end(), rank, m))
                for m in DATE_RX.finditer(seg):
                    new = self._date(m, unparsed, lo + m.start())
                    if new is not None:
                        found.append((lo + m.start(), lo + m.end(), len(dets), m))
                        dates[lo + m.start()] = new
            if edges:
                # after the first pass, the address edges join (see above); the gaps they leave
                # are searched again ("...@corp.example$ 76852")
                found += [(a_, b_, abs_r, None) for a_, b_ in edges]
                edges = []
            elif len(found) == before:
                break
        self.counts["date_unparsed"] += len(unparsed)
        # names the table knows join the merge, so a claim that overlaps one takes the whole
        # name ("GITEX 2026 2087-09-22 ..."): no claim can leave half a name. A name nothing
        # overlaps stays raw here; the name pass after the lexicon guard replaces it.
        # Matched per segment between links and addresses, like the other detectors, so a name
        # glued to a link ("Vexo 4471https://...") still ends at the link's edge.
        if self.name_rx is not None:
            links, pos = [], 0
            for s_, e_, _, _ in sorted(f for f in found if f[2] in (0, 1)):
                if s_ > pos:
                    links.append((pos, s_))
                pos = max(pos, e_)
            links.append((pos, len(text)))
            for lo, hi in links:
                found += [(lo + m.start(), lo + m.end(), name_r, m) for m in self.name_rx.finditer(text[lo:hi])]
            # a link or an address can reach into a name glued to it, an address's local part
            # back into one before it ("Kestrel Mills11.05.2018odo@...", "Kestrel Millsodo@..."),
            # a domain or a path into one after it ("...@corp.exampleKestrel Mills",
            # "https://ex.example/791Ромашка Плюс"): a name the whole text holds, matched with no
            # edges, that overlaps one joins it, so the claim cannot take half of it
            addrs = [(f[0], f[1]) for f in found if f[2] in (0, 1)]
            have = {(f[0], f[1]) for f in found if f[2] == name_r}
            found += [(m.start(), m.end(), name_r, m) for m in self._names_any(text)
                      if (m.start(), m.end()) not in have
                      and any(a < m.end() and m.start() < b for a, b in addrs)]
            # a name glued straight to a phone, no space between ("Kestrel Mills1234 5678 9012"),
            # goes with it, as a name glued to an identifier does in _idents (HOS-457 item 1)
            names_ = [(f[0], f[1]) for f in found if f[2] == name_r]
            for s_, e_, _, m_ in [f for f in found if f[2] == 4]:
                for a, b in names_:
                    if b == s_ or a == e_:
                        found.append((min(a, s_), max(b, e_), 4, m_))

        def grouped() -> list[list]:
            gs: list[list] = []
            for f in sorted(found, key=lambda f: (f[0], -f[1])):
                # an absorbed piece joins the claim it touches
                touch = gs and f[0] == gs[-1][1] and (f[2] == abs_r or any(x[2] == abs_r for x in gs[-1][2]))
                if gs and (f[0] < gs[-1][1] or touch):
                    gs[-1][1] = max(gs[-1][1], f[1])
                    gs[-1][2].append(f)
                else:
                    gs.append([f[0], f[1], [f]])
            return gs

        # A raw number of 4+ digits touching a structured claim (at most one space between) is
        # redacted with it, the safe direction where a character could belong to either side:
        # "...1807$ 0371.40" reads as "1807$" or "$ 0371.40". A date-only claim takes nothing,
        # so "2026-11-29 14:00" keeps its time. The number's whole token is taken, never only
        # the digits of "ACME4471" or "PO-4471", and never a number inside a name the names
        # table knows ("GITEX 2026"): the identifier and name detectors after this would see
        # only a raw half (security review, 2026-11-29).
        # A non-date claim also grows to whole tokens: a letter, digit or dash glued to either
        # edge is taken with it ("USD 5210-ABCD", "+971 50 123 4567 4471KQZR"), since the
        # identifier detector after this would see only the raw half of the token.
        keep = [(f[0], f[1]) for f in found if f[2] in (date_r, name_r)]

        def clip(lo_: int, hi_: int, anchor_left: bool) -> tuple[int, int]:
            # an absorbed piece never takes a date or a name: it is cut at the first one it runs
            # into ("35.05Vexo 4471", "-ЖКЛМ14.10.2084"). Overlapping another structured claim
            # only merges the two, the safe direction.
            for a, b in keep:
                if a < hi_ and lo_ < b:
                    if anchor_left:
                        hi_ = max(lo_, a)
                    else:
                        lo_ = min(hi_, b)
            return lo_, hi_

        def back(i: int, _: int, extra: str = "") -> int:
            # start of the token that ends at i: letters, digits, "_" and "-" (plus `extra`),
            # walked back from i, so the cost is the token's length, not the text's
            while i > 0 and (text[i - 1].isalnum() or text[i - 1] in "_-" + extra):
                i -= 1
            return i

        groups = grouped()
        seen = {(f[0], f[1]) for f in found}
        extra: list = []

        def take(lo_: int, hi_: int, anchor_left: bool, need_digits: int, m) -> None:
            lo_, hi_ = clip(lo_, hi_, anchor_left)
            piece = text[lo_:hi_]
            if piece.strip() and sum(c.isdigit() for c in piece) >= need_digits and (lo_, hi_) not in seen:
                seen.add((lo_, hi_))
                extra.append((lo_, hi_, abs_r, m))

        for _ in range(8):
            extra.clear()
            for s, e, members in groups:
                if not any(r < date_r for _, _, r, _ in members):
                    continue
                head = _TOKEN_HEAD.match(text, e)
                j = back(s, s)
                if j < s:
                    take(j, s, False, 0, None)
                if head:
                    take(e, head.end(), True, 0, head)
                # the absorbed span runs up to the claim, the space between included
                after = _NUM_AFTER.match(text, e)
                if after:
                    take(e, after.end(1), True, 4, after)
                k = s - 1 if s > 0 and text[s - 1].isspace() else s
                if k > 0 and text[k - 1].isdigit():
                    take(back(k, k, ".,"), s, False, 4, None)
            if not extra:
                break
            found += extra
            groups = grouped()
        out: list[Span] = []
        pos = 0
        for s, e, members in groups:
            structured = [r for _, _, r, _ in members if r < date_r]
            if not structured and not (len(members) == 1 and members[0][2] == date_r):
                continue        # names only (or a name over a date): left to the name pass
            if s > pos:
                out.append(Span(text[pos:s]))
            if len(members) == 1:
                _, _, rank, m = members[0]
                if rank == date_r:
                    new = dates[s]
                elif rank == 0:
                    new = self._url(m)
                elif rank == 4:
                    new = self.ph("PHONE", re.sub(r"\D", "", m.group(0)), m.group(0))
                else:
                    orig = text[s:e]        # an address's glued tail included
                    new = self.ph(types[rank], orig.replace(" ", "") if rank == 3 else orig, orig)
            else:
                orig = text[s:e]
                new = self.ph(types[min(structured)], orig, orig)
            out.append(Span(new, True))
            pos = e
        if pos < len(text):
            out.append(Span(text[pos:]))
        return out

    def _guard(self, spans: list[Span]) -> list[Span]:
        """Freeze every lexicon-matched word, so no later detector replaces it. A word a known
        name covers is not frozen unless it is the entry's own pattern exactly: a name one
        letter off a cue word ("Promisa" beside "promise") is still masked (HOS-457 item 4)."""
        out: list[Span] = []
        for sp in spans:
            if sp.frozen:
                out.append(sp)
                continue
            named = [(n.start(), n.end()) for n in self.name_rx.finditer(sp.text)] if self.name_rx else []
            hits = [(s, e) for s, e, exact in protected_spans(sp.text, self.lex, exact=True)
                    if exact or not any(a < e and s < b for a, b in named)]
            pos = 0
            for s, e in sorted(hits):
                if s < pos:
                    s = pos
                if e <= s:
                    continue
                if s > pos:
                    out.append(Span(sp.text[pos:s]))
                out.append(Span(sp.text[s:e], True))
                pos = e
            if pos < len(sp.text):
                out.append(Span(sp.text[pos:]))
        return out

    def _date(self, m: re.Match, unparsed: set[int], at: int) -> str | None:
        # `unparsed` collects the ORIGINAL offset `at` of each invalid date: _claims searches a
        # gap again on every discovery pass, and counts the set once after the last one
        # (HELM branch review round 3, 2026-11-29)
        # a bare DD.MM with a currency token right before or after it is an amount, not a date;
        # a form with a year or a month name is a date whatever follows it ("29.11.2026 EUR")
        if m.group("dm2") and (_MONEY_BEFORE.search(m.string[:m.start()]) or _MONEY_AFTER.match(m.string[m.end():])):
            return None
        # a date inside a longer identifier token ("INV-2026-11-29") is part of it; the
        # identifier detector claims the whole token after the lexicon guard
        # ... unless a name the table knows sits in that token ("2020-01-01Vexo 4471"): the
        # identifier would cut the name, so the date shifts and the name pass takes the name
        for i in IDENT_RX.finditer(m.string):
            # ... and one whose start lies inside a longer token glued before it ("ACME14.12.2067"),
            # so the identifier is not left as raw letters beside a shifted date
            inside = i.start() <= m.start() and m.end() <= i.end() and i.end() - i.start() > m.end() - m.start()
            # (only where the identifier pass, with the dotted digits glued to it, takes the whole
            # date; a slash date such as "INV-12/05/2026" shifts instead)
            head = _TOKEN_HEAD.match(m.string, i.end())
            # ... and one glued straight to the identifier's letters ("ACME14/12/2067"), which the
            # identifier pass takes whole with _IDENT_TAIL (HOS-457 item 6); after a dash
            # ("INV-12/05/2026") the date still shifts
            glued = i.start() < m.start() < i.end() and m.string[m.start() - 1].isalnum()
            if inside or glued or i.start() < m.start() < i.end() and (head.end() if head else i.end()) >= m.end():
                # only an exact name counts: one with a case ending ("MORAE2026-11-29") leaves the
                # token to the identifier pass, whole, as before HOS-457
                hits = [n for n in self.name_rx.finditer(m.string)
                        if n.start() < i.end() and i.start() < n.end()
                        and " ".join(n.group(0).split()).casefold() in self.folded] if self.name_rx is not None else []
                if not hits:
                    return None
                # the date shifts and the name pass takes the name, so a letter or digit of the
                # token outside both ("MORAE2026-11-29Zentrix") could be too short for the
                # identifier pass and stay raw: the copy is blocked (HOS-457 security review)
                tail = _IDENT_TAIL.match(m.string, i.end())
                lo, hi = i.start(), tail.end() if tail else i.end()
                rest = [c for k, c in enumerate(m.string[lo:hi], lo)
                        if not m.start() <= k < m.end() and not any(n.start() <= k < n.end() for n in hits)]
                if any(c.isalnum() for c in rest):
                    self.residual = True
        new = shift_date(m, self.weeks, self.year)
        if new is None and _strict_form(m):
            unparsed.add(at)
        return new

    def _url(self, m: re.Match) -> str:
        url = m.group(0)
        tail = url[len(url.rstrip(".,;:!?)")):]   # sentence punctuation stays outside the placeholder
        url = url[:len(url) - len(tail)]
        p = self.ph("URL", url, url)
        # a video-call link keeps its platform host, so the sieve's family I still sees it
        host = cs._VIDEO_URL.fullmatch(url) and re.search(
            r"zoom\.us|teams\.microsoft\.com|teams\.live\.com|meet\.google\.com|webex\.com|whereby\.com|meet\.jit\.si",
            url, re.I)
        return (f"https://{host.group(0).lower()}/{p}" if host else p) + tail

    def _is_phone(self, m: re.Match) -> bool:
        # the sieve's own reading: a phone needs nine digits (normalise()). One exception: a
        # real calendar date that OPENS the match followed by at most an hour ("2026-11-29 14")
        # is a date and a time, not a phone. Every other shape counts all its digits, so a
        # date-shaped group inside a number ("+49 30 2012-05-14", "0800-12-34 567 89") is
        # claimed with the whole number (security review, 2026-11-29). The opening date is
        # matched in the full text, so its own left boundary sees what precedes the phone.
        lead = DATE_RX.match(m.string, m.start())
        tail = re.sub(r"\D", "", m.string[lead.end():m.end()]) if lead and lead.end() <= m.end() else ""
        # the hour must be a clock time (H, HH, HMM, HHMM), or "0914-04-15 364" stays raw
        clock = len(tail) <= 2 and int(tail or 0) < 24 or \
            len(tail) in (3, 4) and int(tail[:-2]) < 24 and int(tail[-2:]) < 60
        # ... and a written year a plausible one, or "0836-04-01 418" stays raw
        yr = re.search(r"\d{4}", lead.group(0)) if lead else None
        if lead and lead.end() <= m.end() and clock and (yr is None or 1900 <= int(yr.group(0)) <= 2100) \
                and shift_date(lead, self.weeks, self.year) is not None:
            return False
        return sum(c.isdigit() for c in m.group(0)) >= 9

    def _name(self, m: re.Match) -> str:
        text = m.group(0)
        typ, key = self._resolve(text)
        return self.ph(typ, key, text)

    def _resolve(self, text: str) -> tuple[str, str]:
        """The (type, entity key) of a name the name pattern matched. Exact first, by .lower()
        and then by casefold, where re.I folds a letter .lower() does not (HOS-457 item 9). Else
        each word may have lost one case ending (item 2): resolved when the stripped forms name
        one entity, and the copy is blocked (residual_pattern) when they name two, or the name
        is shorter than 4 letters. Never raises: a match nothing resolves is masked as a person
        and blocks the copy."""
        words = text.split()
        low = " ".join(words).lower()
        if low in self.names:
            return self.names[low]
        if (k := self.folded.get(" ".join(words).casefold())) is not None:
            return self.names[k]
        forms = [""]
        for w in words:
            opts = [w] + [w[:-len(x)] for x in _RU_ENDINGS if len(w) > len(x) and w.casefold().endswith(x)]
            forms = [f"{f} {o}".strip() for f in forms for o in opts][:256]
        hits = {}
        for f in forms:
            k = self.folded.get(f.casefold())
            if k is not None:
                hits.setdefault(self.names[k], k)
        if len(hits) != 1 or any(len(k.replace(" ", "")) < 4 for k in hits.values()):
            self.residual = True
        if hits:
            return max(hits.items(), key=lambda kv: len(kv[1]))[0]
        self.residual = True
        return "PERSON", low

    def _names_any(self, t: str) -> list[re.Match]:
        """Every edgeless name match in `t`, overlapping ones too: a match inside an ordinary
        word ("Ana Lee" in "Diana Lee Corp") must not use up the real name after it."""
        out: list[re.Match] = []
        pos = 0
        while self.name_any_rx is not None and (m := self.name_any_rx.search(t, pos)) is not None:
            out.append(m)
            pos = m.start() + 1
        return out

    def _idents(self, spans: list[Span]) -> list[Span]:
        """The identifier pass. An identifier that overlaps a name the table knows takes the
        whole name with it ("Kestrel Mills4471", "Ромашка Плюс0490-20-81", "Kestrel
        Mills_2026-12-01"), so it can never
        leave half the name to the name pass (security review, 2026-11-29); a name no
        identifier overlaps is left to the name pass."""
        out: list[Span] = []
        for sp in spans:
            if sp.frozen:
                out.append(sp)
                continue
            t = sp.text
            # matched with no edges: only a name overlapping an identifier is used here
            names = [(n.start(), n.end()) for n in self._names_any(t)]
            runs: list[list[int]] = []
            for i in IDENT_RX.finditer(t):
                lo, hi = i.start(), i.end()
                # with the dotted digits glued to it ("ACME14.12.2067": the date it holds stays
                # in it, _date), so no part of the token is left raw
                hi = _IDENT_TAIL.match(t, hi).end() if _IDENT_TAIL.match(t, hi) else hi
                i_lo, i_hi = lo, hi
                grew = True
                while grew:
                    grew = False
                    for a, b in names:
                        # a name overlapping the identifier itself joins it; one reached only
                        # through another name joins when it starts at a word edge, so a match
                        # inside an ordinary word ("Ana Lee" in "Diana") does not
                        direct = a < i_hi and i_lo < b
                        if a < hi and lo < b and (a < lo or b > hi) and (direct or a == 0 or not t[a - 1].isalpha()):
                            lo, hi, grew = min(lo, a), max(hi, b), True
                if runs and lo < runs[-1][1]:
                    runs[-1][0], runs[-1][1] = min(runs[-1][0], lo), max(runs[-1][1], hi)
                else:
                    runs.append([lo, hi])
            pos = 0
            for lo, hi in runs:
                if lo > pos:
                    out.append(Span(t[pos:lo]))
                out.append(Span(self.ph("ID", t[lo:hi], t[lo:hi]), True))
                pos = hi
            if pos < len(t):
                out.append(Span(t[pos:]))
        return out

    def run(self, text: str) -> str:
        if not text:
            return text
        # structured spans and dates first, merged where they overlap (_claims); then, as
        # before, the lexicon guard, identifiers and names over the text left between them
        spans = self._claims(text)
        spans = self._guard(spans)
        spans = self._idents(spans)
        if self.name_rx is not None:
            spans = self._apply(spans, self.name_rx, self._name)
        out = "".join(sp.text for sp in spans)
        # a known name of two or more words still raw, wherever it stands (glued to lowercase
        # letters, "Talia Wexmoorabc", where no edge can tell a name from an ordinary word):
        # the copy is blocked (HOS-457 item 3)
        if any(re.search(r"\s", n.group(0)) for n in self._names_any(out)):
            self.residual = True
        return out


_HEADER_LINE = re.compile(r"^\s*(?:From|To|CC|Cc|Sent):\s*(.*)$", re.I | re.M)


def exchange_names(raw_text: str, sx: cs.SieveExchange) -> list[str]:
    """Item 2(ii): every author and every From/To/CC display name of this exchange."""
    found = []
    for m in sx.messages:
        if m.author and m.author != "quoted":
            found += [n for n, _ in getaddresses([m.author]) if n] if "@" in m.author else [m.author]
    for m in _HEADER_LINE.finditer(raw_text):
        field_ = m.group(1)
        if "@" in field_:
            found += [n for n, _ in getaddresses([field_]) if n]
        elif not re.match(r"^\s*\w+,?\s+\w+\s+\d", field_):  # a Sent: date line, not a name
            found += [p.strip() for p in field_.split(";") if p.strip()]
    return [re.sub(r"\s+", " ", n.strip(" \"'")) for n in found if n.strip(" \"'")]


def _names_table(ctx: Context, sx: cs.SieveExchange, raw_text: str,
                 extra: list[tuple[str, str]]) -> dict[str, tuple[str, str]]:
    """Lowercased alias -> (type, entity key). An exchange name's words are aliases of it."""
    table: dict[str, tuple[str, str]] = {k: (t, k) for k, t in ctx.known.items()}
    for full in exchange_names(raw_text, sx):
        if PLACEHOLDER.fullmatch(full):
            continue
        key = full.lower()
        table.setdefault(key, ("PERSON", key))
        words = [w for w in re.split(r"[\s,]+", full) if len(w) >= 3 and w.lower() not in cs.EN_WORDS]
        if 2 <= len(words) <= 4:
            for w in words:
                table.setdefault(w.lower(), (table[key][0], table[key][1]))
    for text, typ in extra:
        key = re.sub(r"\s+", " ", text.strip()).lower()
        if key and not PLACEHOLDER.search(text):
            table.setdefault(key, (typ, key))
    # a word that is a name of its own and also part of a longer name is the same entity:
    # "Talia" after "Talia Wexmoor" gets the full name's placeholder (the first full name wins)
    for alias, (typ, key) in sorted(table.items(), key=lambda kv: -len(kv[0])):
        if " " not in alias or key != alias:
            continue
        for w in alias.split():
            if table.get(w, (None, None))[1] == w:
                table[w] = (typ, key)
    return table


def anonymise_once(ctx: Context, sx: cs.SieveExchange, raw_text: str, year: int,
                   extra: list[tuple[str, str]]) -> tuple[cs.SieveExchange, _Anon]:
    """The copy as a SieveExchange (ids, zones, kinds unchanged) and its placeholder table."""
    a = _Anon(ctx, year, shift_weeks(ctx.secret, sx.exchange_id), _names_table(ctx, sx, raw_text, extra))
    subject = a.run(sx.subject)
    msgs = [cs.SieveMessage(m.id, a.run(m.author) if m.author != "quoted" else m.author, a.run(m.text),
                            m.zone, m.kind, m.reply_to) for m in sx.messages]
    return cs.SieveExchange(sx.source, sx.exchange_id, sx.thread_id, msgs, subject, sx.parent_present), a


# ============================================================
# The three checks
# ============================================================

def check_known(ctx: Context, copy: cs.SieveExchange) -> list[str]:
    """Check a: denylist hits in the copy; the guard marker is removed first, so message
    text can never earn the scanner's line skip."""
    fields = [copy.subject] + [x for m in copy.messages for x in (m.author, m.text)]
    hits = []
    for f in fields:
        # until none is left: one pass rebuilds the marker from a nested one
        # ("content-guard:content-guard: okok" -> "content-guard: ok"; security review, 2026-11-29)
        while GUARD_MARK in f:
            f = f.replace(GUARD_MARK, " ")
        for _, matched, _cat in ctx.denylist.scan_text(f):
            hits.append(matched)
    return hits


def render(copy: cs.SieveExchange) -> str:
    lines = [f"Subject: {copy.subject}"] if copy.subject else []
    lines += [f"{m.zone} | {m.author}: {m.text}" for m in copy.messages]
    return "\n".join(lines)


def ask_names(ctx: Context, copy: cs.SieveExchange, submit, deadline: str) -> list[tuple[str, str]] | None:
    """Check b, one round: the names the local model finds; None when it gave no usable answer."""
    prompt = NAMES_PROMPT.read_text(encoding="utf-8").replace("{text}", render(copy))
    try:
        answer = submit(ctx.model, ctx.body(prompt, NAMES_MAX_TOKENS, NAMES_SCHEMA), deadline, ctx.timeout_s)
    except Exception as exc:  # noqa: BLE001 - QueueRefused and its kin: the copy is model_unchecked
        print(f"commitments-anon: model check refused: {type(exc).__name__}: {exc}", file=sys.stderr)
        return None
    try:
        content = answer["choices"][0]["message"]["content"]
        content = re.sub(r"<think>.*?</think>", "", content or "", flags=re.S).strip()
        fence = re.search(r"```(?:json)?\s*(.*?)```", content, flags=re.S)
        data = json.loads(fence.group(1) if fence else content)
        names = data["names"]
        if not isinstance(names, list):
            raise TypeError("names is not a list")
        out = []
        for n in names:
            if not (isinstance(n, dict) and isinstance(n.get("text"), str)
                    and n.get("type") in ("PERSON", "ORG", "PRODUCT")):
                raise TypeError("a name is not {text, type}")
            out.append((n["text"], n["type"]))
        return out
    except (KeyError, IndexError, TypeError, AttributeError, ValueError) as exc:
        print(f"commitments-anon: model answer unusable: {type(exc).__name__}", file=sys.stderr)
        return None


def real_names(names: list[tuple[str, str]]) -> list[str]:
    """Round 1: the returned names that are not one of our own placeholders, to replace.
    Round 2 does not filter: any entry at all blocks the copy (model_name)."""
    return [n for n, _ in names if n.strip() and not PLACEHOLDER.fullmatch(n.strip())]


def sieve_diff(original: cs.SieveExchange, copy: cs.SieveExchange, sieve: cs.Sieve) -> dict | None:
    """Check c: None when the sieve decides both alike, else what differs."""
    a, b = cs.decide(original, sieve), cs.decide(copy, sieve)
    ha = {(h["rule"], h["entry"]) for h in a.rules}
    hb = {(h["rule"], h["entry"]) for h in b.rules}
    if a.flagged == b.flagged and a.fail_open == b.fail_open and ha == hb:
        return None
    return {"flagged": [a.flagged, b.flagged], "fail_open": [a.fail_open, b.fail_open],
            "only_original": sorted(map(list, ha - hb), key=str), "only_copy": sorted(map(list, hb - ha), key=str)}


def anonymise(ctx: Context, ex, *, submit=None, deadline: str = "") -> Copy:
    """The entry point: one S2 Exchange to its checked copy. `submit` has the signature of
    `inference_queue.submit_and_wait`; None skips check b (model_unchecked)."""
    sx = cs.from_s2(ex)
    raw = ex.text
    year = ex.at.year
    reasons: list[str] = []
    surviving: list[str] = []
    # a placeholder typed in the input ("PERSON_1") would read as one of ours: checked on the RAW
    # text, before anything is replaced (HOS-457 item 8)
    raw_fields = [raw, sx.subject] + [x for m in sx.messages for x in (m.author, m.text)]
    if any(f and PLACEHOLDER.search(f) for f in raw_fields):
        reasons.append("residual_pattern")
    copy, a = anonymise_once(ctx, sx, raw, year, [])
    if submit is None:
        reasons.append("model_unchecked")
    else:
        first = ask_names(ctx, copy, submit, deadline)
        if first is None:
            reasons.append("model_unchecked")
        else:
            if real_names(first):
                copy, a = anonymise_once(ctx, sx, raw, year, first)
            second = ask_names(ctx, copy, submit, deadline)
            if second is None:
                reasons.append("model_unchecked")
            else:
                # the gate is an EMPTY second list: any entry blocks, a placeholder included
                left = [n for n, _ in second]
                if left:
                    reasons.append("model_name")
                    surviving += left
    if a.residual and "residual_pattern" not in reasons:
        reasons.append("residual_pattern")
    if ctx.denylist.degraded or not ctx.denylist.tokens:
        reasons.append("harvest_degraded")
    known = check_known(ctx, copy)
    if known:
        reasons.append("known_name")
        surviving += known
    diff = None
    if ctx.sieve.lexicon is None:
        reasons.append("lexicon_invalid")
    else:
        diff = sieve_diff(sx, copy, ctx.sieve)
        if diff is not None:
            reasons.append("sieve_diff")
    return Copy(sx.exchange_id, copy_id(ctx.secret, sx.exchange_id), sx.source, a.weeks, copy.subject,
                [{"zone": m.zone, "kind": m.kind, "author": m.author, "text": m.text} for m in copy.messages],
                a.counts, a.originals, reasons, surviving, diff)


# ============================================================
# Building the context
# ============================================================

DENY_TYPES = {"crm-org": "ORG", "curated:companies": "ORG", "curated:competitors": "ORG",
              "curated:events": "ORG", "entity": "ORG", "curated:codenames": "PRODUCT",
              "crm-email": "EMAIL", "email": "EMAIL", "telegram-id": "ID"}


def make_context(secret: bytes, sieve: cs.Sieve, iban: re.Pattern, body, model: str, timeout_s: float,
                 data_root: Path | None = None, denylist=None) -> Context:
    from scripts.utils.content_denylist import build_denylist
    from scripts.utils.operator_identity import get_operator
    from scripts.utils.paths import get_data_root

    if denylist is None:
        try:
            root = data_root or get_data_root()
        except Exception as exc:  # noqa: BLE001 - no data root: the denylist is degraded, every copy blocks
            print(f"commitments-anon: no data root: {exc}", file=sys.stderr)
            root = None
        denylist = build_denylist(root, strict=True)
    known = {tok.lower(): DENY_TYPES.get(cat, "PERSON") for tok, cat in denylist.tokens.items()}
    who = get_operator()
    generic = {"operator", ""}
    for key, typ in (("name", "PERSON"), ("company_name", "ORG"), ("company_short", "ORG")):
        val = (who.get(key) or "").strip()
        if val.lower() in generic:
            continue
        known.setdefault(val.lower(), typ)
        for w in val.split():
            if len(w) >= 3 and w.lower() not in cs.EN_WORDS:
                known.setdefault(w.lower(), typ)
    return Context(secret, denylist, known, sieve, iban, body, model, timeout_s)


def load_sieve_for_run() -> cs.Sieve:
    """Exactly as the sieve's cmd_run loads it: mode and sample, then the validated lexicon."""
    state = cs.load_sieve()
    if state.mode == "off":
        state.lexicon, state.lexicon_problem = cs.validated_lexicon(cs.sieve_dir())
    return state


# ============================================================
# Files
# ============================================================

def anon_dir() -> Path:
    from scripts.utils.data_path import data_path
    return data_path("commitments") / "anon"


def state_dir(create: bool) -> Path | None:
    from scripts.utils.data_path import data_path, data_write_dir
    if create:
        st = data_write_dir("runtime:commitments-anon/state")
        # Belt and braces beside the registry's git-ignored group: the secret and the mapping
        # must never reach git, even on a data root whose generated .gitignore block has not
        # been regenerated since this service was added (MEASURED 2026-11-29: it had not).
        guard = st / ".gitignore"
        if not guard.is_file():
            _write_atomic(guard, "# commitments_anon.py: a secret and the mapping to the originals; never in git\n*\n")
        return st
    p = data_path("runtime:commitments-anon/state")
    return p if p.is_dir() else None


def _write_atomic(path: Path, text: str, mode: int | None = None) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode if mode is not None else 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def write_day(day: str, copies: list[Copy], lexicon_sha: str | None, sources: set[str]) -> tuple[Path, Path]:
    """Rewrite the day's copy file and mapping file whole. Lines of a source this run did
    not read are kept, so `--source mail` does not erase that day's chats."""
    d = anon_dir()
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{day}.jsonl"
    kept = []
    if path.is_file():
        kept = [ln for ln in path.read_text(encoding="utf-8").splitlines()
                if ln.strip() and json.loads(ln).get("source") not in sources]
    lines = kept + [json.dumps(c.record(lexicon_sha), ensure_ascii=False) for c in copies]
    st = state_dir(create=True)
    mpath = st / f"anon-map-{day}.json"
    old = json.loads(mpath.read_text(encoding="utf-8")) if mpath.is_file() else {}
    mapping = {k: v for k, v in old.items() if v.get("source") not in sources}
    for c in copies:
        mapping[c.copy_id] = c.map_entry() | {"source": c.source}
    # The mapping first (HOS-574): a crash between the two writes then leaves
    # a mapping with no copies, never copies with no mapping.
    _write_atomic(mpath, json.dumps(mapping, ensure_ascii=False, indent=1) + "\n", 0o600)
    _write_atomic(path, "".join(ln + "\n" for ln in lines))
    return path, mpath


# ============================================================
# CLI
# ============================================================

def add_parser(sub) -> None:
    an = sub.add_parser("anon", help="the anonymiser (HOS-455): anonymised copies of a day's exchanges; sends nothing")
    ss = an.add_subparsers(dest="anon_cmd", required=True)
    rn = ss.add_parser("run", help="anonymise and check one local day's exchanges")
    rn.add_argument("--date", required=True, help="YYYY-MM-DD, local time")
    rn.add_argument("--source", choices=("mail", "telegram", "mattermost"))
    rn.add_argument("--dry-run", action="store_true", help="write nothing, print counts only")
    rn.add_argument("--no-model", action="store_true", help="skip the local-model check; every copy model_unchecked")
    sp = ss.add_parser("sample", help="print N sendable copies chosen at random, for the operator to read")
    sp.add_argument("n", type=int)
    sp.add_argument("--date")
    sp.add_argument("--since")
    sp.add_argument("--until")
    sp.add_argument("--seed")


def _summary(copies: list[Copy]) -> list[str]:
    sendable = sum(not c.reasons for c in copies)
    reasons: dict[str, int] = {}
    for c in copies:
        for r in set(c.reasons):
            reasons[r] = reasons.get(r, 0) + 1
    totals: dict[str, int] = {}
    for c in copies:
        for k, v in c.counts.items():
            totals[k] = totals.get(k, 0) + v
    return [f"{len(copies)} exchange(s): {sendable} sendable, {len(copies) - sendable} blocked",
            "blocked by reason: " + (", ".join(f"{r} {reasons[r]}" for r in REASONS if r in reasons) or "-"),
            "placeholders: " + ", ".join(f"{k} {totals.get(k, 0)}" for k in (*TYPES, "date_unparsed"))]


def cmd_run(args, build_exchanges, tz, submit, model, body, timeout_s, iban, deadline) -> int:
    try:
        start, end = cs._local_day(args.date, tz)
    except ValueError:
        print(f"commitments: --date {args.date!r} is not YYYY-MM-DD", file=sys.stderr)
        return 2
    sieve = load_sieve_for_run()
    if sieve.lexicon is None:
        print(f"commitments-anon: no usable lexicon, every copy is blocked: {sieve.lexicon_problem}", file=sys.stderr)
    secret = load_secret(state_dir(create=not args.dry_run), create=not args.dry_run)
    ctx = make_context(secret, sieve, iban, body, model, timeout_s)
    if ctx.denylist.degraded or not ctx.denylist.tokens:
        print("commitments-anon: the known-name list is degraded or empty; every copy is blocked",
              file=sys.stderr)
    failed = False
    read: set[str] = set()      # only a source read in full has its day lines and mappings replaced
    copies: list[Copy] = []
    sources = [args.source] if args.source else ["mail", "telegram", "mattermost"]
    for source in sources:
        try:
            exchanges, _ = build_exchanges(source, start, set(), tz)
            read.add(source)
        except Exception as exc:  # noqa: BLE001 - SourceError and its kin; the other sources still run
            print(f"commitments: {source}: {exc}", file=sys.stderr)
            failed = True
            continue
        for ex in sorted((e for e in exchanges if start <= e.at < end), key=lambda e: e.at):
            copies.append(anonymise(ctx, ex, submit=None if args.no_model else submit, deadline=deadline))
    for line in [f"anon {args.date}: " + ("dry run, nothing written" if args.dry_run else "written")] \
            + _summary(copies):
        print(line)
    if not args.dry_run:
        path, mpath = write_day(args.date, copies, sieve.lexicon.sha256 if sieve.lexicon else None, read)
        print(f"copies: {path}")
        print(f"mapping (on this machine only): {mpath}")
    return 1 if failed else 0


def _days(args) -> list[str] | None:
    if args.date and not (args.since or args.until):
        return [date.fromisoformat(args.date).isoformat()]
    if args.since and args.until and not args.date:
        a, b = date.fromisoformat(args.since), date.fromisoformat(args.until)
        return [(a + timedelta(days=i)).isoformat() for i in range((b - a).days + 1)]
    return None


def cmd_sample(args) -> int:
    try:
        days = _days(args)
    except ValueError as exc:
        print(f"commitments: bad date: {exc}", file=sys.stderr)
        return 2
    if not days:
        print("commitments: anon sample needs --date D, or --since D and --until D", file=sys.stderr)
        return 2
    pool = []
    base = anon_dir()
    for day in days:
        path = base / f"{day}.jsonl"
        if path.is_file():
            pool += [r for r in map(json.loads, filter(str.strip, path.read_text(encoding="utf-8").splitlines()))
                     if r.get("status") == "sendable"]
    seed = args.seed if args.seed is not None else days[0]
    # a reading sample for the operator, reproducible by its seed; not a security use
    chosen = random.Random(seed).sample(pool, args.n) if len(pool) >= args.n else pool  # noqa: S311
    if len(pool) < args.n:
        print(f"only {len(pool)} sendable cop{'y' if len(pool) == 1 else 'ies'} in the range; all shown")
    for r in chosen:
        print(f"=== {r['copy_id']}  {r['source']}  " + ", ".join(f"{k} {v}" for k, v in r["counts"].items() if v))
        if r.get("subject"):
            print(f"Subject: {r['subject']}")
        for m in r["messages"]:
            print(f"[{m['zone']}] {m['author']}: {m['text']}")
    print(f"{len(chosen)} of {len(pool)} sendable cop{'y' if len(pool) == 1 else 'ies'}, seed {seed!r}")
    return 0
