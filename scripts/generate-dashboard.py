#!/usr/bin/env python3
"""
CEO Morning Dashboard Generator

Aggregates CRM health and the promises in the contact cards, pipeline,
calendar, email, strategy, hiring, content cadence, data freshness, the newest
mail review, the Action Queue and the tracker's untriaged issues into one HTML
page laid out as design 11c (HOS-449). Self-contained (inline CSS and fonts,
one small inline script that opens a deal row, nothing fetched beyond the
Google Fonts fallback). A source that cannot be read says "not available".

Usage:
    python scripts/generate-dashboard.py                     # HTML only
    python scripts/generate-dashboard.py --pdf               # HTML + PDF
    python scripts/generate-dashboard.py --output-dir DIR    # custom output dir

Coverage: none live. Both of the runs that held this dashboard, one on the
morning calendar's timezone and one on the pipeline table, were parked in the
2026-09-21 test-suite split. A regression now shows up in the dashboard itself.
"""

import argparse
import base64
import functools
import html
import json
import re
import shutil
import subprocess
import sys
import unicodedata
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.utils.operator_identity import company_brand, get_operator  # noqa: E402

# The company's short name in the menu's logo block, from operator.yaml; a
# clone with none configured shows "Morning" alone.
_CO_SHORT = company_brand()[1]
from scripts.utils.brand_assets import BrandAssetError, brand_asset_path
from scripts.utils.html_templates import render_template
from scripts.utils.crm import (
    crm_config_path as _crm_config_path,
    parse_config as _crm_parse_config,
    people_path as _crm_people_path,
    scan_contacts as _crm_scan_contacts,
)
from scripts.utils.data_homes import claimed_children
from scripts.utils.data_path import DataPathError, data_path
from scripts.utils.venv_guard import venv_python
from scripts.utils.workspace import get_data_config_dir, get_default_tz, get_knowledge_dir, make_run_clock
from scripts.utils.markdown import frontmatter_date
from scripts.utils.markdown import parse_frontmatter as _parse_fm
from scripts.utils.markdown import parse_md_table
from scripts.utils.odin_cadence import read_cadence_json
from scripts.utils.threads_lib import parse_thread_file, thread_dirs

# ============================================================
# Paths
# ============================================================
SCRIPT_DIR = Path(__file__).resolve().parent
WORKSPACE = SCRIPT_DIR.parent

HTML_TO_PDF_SCRIPT = SCRIPT_DIR / "html-to-pdf.py"
# R10 capture-payoff: the ceo-only cadence script.
ODIN_CADENCE_SCRIPT = SCRIPT_DIR / "odin-cadence.py"


# ============================================================
# Data-root paths - functions, never constants
# ============================================================
def _get_crm_config_path() -> Path:
    """The cadence table. Resolved once in `scripts/utils/crm.crm_config_path()`;
    kept under this name so a fixture can redirect it."""
    return _crm_config_path()


def get_people_file() -> Path:
    """`people`, resolved in `scripts/utils/crm.people_path()`; kept bound here so
    a fixture can point `collect_freshness` elsewhere."""
    return _crm_people_path()


def pipeline_file() -> Path:
    """Resolved at call time, never at import.

    Every path below reaches `get_knowledge_dir()` or `data_path()`, each of
    which reads HEADING_OS_DATA per call, so a repointed root is followed. A
    tree whose registry lacks a name raises `UnknownDataPath`.
    """
    return data_path("pipeline")


def strategy_file() -> Path:
    """The `strategy` record, one file.

    `data_read('strategy')` is deliberately NOT what this calls: it answers with
    three addresses, two of which are not this file, and the panel wants one.
    """
    return data_path("strategy")


def metrics_file() -> Path:
    return data_path("current-data")


def calendar_file() -> Path:
    # Written by scripts/sync-exchange.py under the registry name
    # `exchange-calendar-cache`. A reader asks the same name without creating
    # anything: an absent dump is "NOT SYNCED", and a read that left an empty
    # store behind would be a write from a report.
    return data_path("exchange-calendar-cache") / "upcoming.md"


def email_file() -> Path:
    return data_path("exchange-email-cache") / "inbox-latest.md"


def hiring_file() -> Path:
    return data_path("hiring-pipeline")


def dashboard_dir() -> Path:
    """Where the rendered morning dashboards go: the `dashboard` registry name.

    The one WRITING path in this module; the rest read. The registry names the
    directory, not the dated leaf, which has no records yet by definition.
    """
    return data_path('dashboard')


# The readers below each read one registry name; an unnamed one raises
# `UnknownDataPath`, so a vacated address can never read as "none".

def newsletters_dir() -> Path:
    return data_path('newsletters')


def mail_review_dir() -> Path:
    """Where `scripts/email-sweep.py` writes `sweep-actions-<date>.json`."""
    return data_path("runtime:email-intel/state")


def linkedin_archive_dir() -> Path:
    """Where a PUBLISHED post ends up. `scripts/linkedin-archive.py` `git mv`s
    the staged .md out of `linkedin_dir()` into here, under
    {posts|articles|comments}/{slug}/, so a post counted while it sat
    unpublished stopped being counted the moment it went live.

    A module-level function so the cadence panel can be pointed at a fixture
    rather than the live archive.

    `scripts/linkedin-archive.py::archive_home` is the writer this reads
    behind, and since HOS-5 phase 6 it asks for the SAME registry name, so the
    two cannot end up on different answers the way two hand-joined literals
    could.
    """
    return data_path('linkedin-archive')


def knowledge_dir() -> Path:
    return get_knowledge_dir()


def odin_brain_dir() -> Path:
    return data_path('odin-brain')


# Canonical brand assets (per the corporate style guide, the registry name
# `corporate-style-guide` in the data repository) are asked of the private
# manifest by key in `brand_font_b64`: a datastore filename is itself private
# (scripts/utils/brand_assets.py).
def load_font_b64(path):
    """Read a WOFF2 font file and return a base64-encoded data URI string.
    Returns empty string if missing - caller falls back to system fonts."""
    if not path.exists():
        return ""
    return base64.b64encode(path.read_bytes()).decode("ascii")


def _missing_asset(missing, name, why):
    """Name a brand asset the page is drawn without: on stderr with the reason,
    and in `missing`, which the page itself prints."""
    print(f"[generate-dashboard] brand asset missing: {name} ({why})", file=sys.stderr)
    missing.append(name)


def brand_font_b64(key, missing):
    """The brand face registered under `key` as base64, or "" with the miss named.

    A fresh data folder has no brand-asset manifest, and `brand_asset_path`
    refuses rather than guess a filename (scripts/utils/brand_assets.py). That
    refusal used to end the whole run (HOS-483, MEASURED 2026-12-05: exit 1 with
    a BrandAssetError traceback). The dashboard now draws without the face and
    says which one it lacks; it never substitutes another brand's.
    """
    try:
        path = brand_asset_path(key)
    except BrandAssetError as exc:
        _missing_asset(missing, f"brand font {key}", exc)
        return ""
    if not path.is_file():
        _missing_asset(missing, f"brand font {key}", f"no file at {path}")
        return ""
    return load_font_b64(path)

# This run's single wall-clock reading, taken at first use rather than at
# import, and memoised: the date and time are read in twenty-two places below, from the output directory name to every age comparison, and one reading keeps a run that
# straddles midnight consistent. Why both: `make_run_clock` in
# scripts/utils/workspace.py.
_clock = make_run_clock()


def _today() -> date:
    """This run's local date. See `_clock`."""
    return _clock().date()


def _now() -> datetime:
    """This run's local timestamp. See `_clock`."""
    return _clock()


def _zone_suffix():
    """" (ZONE)" for the page furniture, or "" when the zone has no name.

    The two headers below printed the literal words "the configured timezone"
    on a page marked "Internal - CEO Eyes Only". `_now()` is built with
    `get_default_tz()`, so the abbreviation was available the whole time.
    """
    zone = _now().tzname()
    return f" ({esc(zone)})" if zone else ""


# ============================================================
# Utilities
# ============================================================
def esc(text):
    """HTML-escaped text; None and "" give "", while a number, 0 included, is printed."""
    if isinstance(text, (int, float)) and not isinstance(text, bool):
        return str(text)
    if not text:
        return ""
    return html.escape(str(text))


def read_file(path):
    """The text of a dashboard source, or "" when this cannot read it.

    Every panel already distinguishes "the source was not read" from "the source
    was empty": the collectors leave `source_read` False on a falsy return and
    `_sync_label` renders that as NOT SYNCED. A file this cannot decode belongs
    in the first of those two states, and until 2026-09-01 it reached neither -
    `read_text(encoding="utf-8")` raised `UnicodeDecodeError` (a ValueError, so
    no relation to the OSError handlers elsewhere on this page) straight out of
    `collect_calendar`, and the whole dashboard died over one byte in one source.

    Announced rather than swallowed, because "" is also what an empty file
    gives: without this line the panel would report NOT SYNCED with the reason
    recorded nowhere.
    """
    if not path.exists():
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"[generate-dashboard] could not read {path}: {exc}",
              file=sys.stderr)
        return ""


# ============================================================
# Data Collectors
# ============================================================
HEALTH_BUCKETS = ("red", "yellow", "green", "gray")


def health_bucket(contact):
    """The card a contact belongs on. Never raises, never silently vanishes.

    `result[c["health"]]` was a bare lookup, so one contact whose health
    scanned as "RED" or "unknown" raised KeyError, which the broad
    `except Exception` in collect_crm_health caught -- leaving the buckets
    HALF filled and commitments_due EMPTY. The Urgent Items panel then read
    "All Clear" while overdue commitments existed.
    """
    health = str(contact.get("health") or "gray").strip().lower()
    if health not in HEALTH_BUCKETS:
        print(f"  Warning: contact {contact.get('name', '?')!r} has health "
              f"{contact.get('health')!r}; counted as gray", file=sys.stderr)
        return "gray"
    return health



def collect_crm_health():
    """Scan CRM contacts via in-process import (no subprocess overhead).

    Replicates the JSON envelope crm-health.py --json produced, then bins
    contacts into red/yellow/green/gray and surfaces commitments due in the
    next 7 days. Behaviour-preserving refactor: previously this shelled out
    to crm-health.py and re-parsed its JSON output.
    """
    result = {"contacts": [], "red": [], "yellow": [], "green": [], "gray": [],
              "commitments_due": [], "total": 0, "failed": ""}
    try:
        config = _crm_parse_config(_get_crm_config_path())
        raw_contacts, _tribe_warnings, _dangling_refs, _stages, _aliases = _crm_scan_contacts(config, today=_today())

        # Normalise to the previous JSON-derived shape: due dates as ISO strings.
        #
        # `.get`, and one try per CONTACT. Every field here was a bare index, so
        # a single contact dict missing a single key raised before ANY bucket was
        # filled; the broad `except` below then returned the empty skeleton and
        # the Urgent Items panel showed "All Clear". `health_bucket` was hardened
        # against exactly that failure shape and the normaliser above it was not,
        # so the same outcome stayed reachable through a different trigger. A bad
        # contact is now dropped alone, and named.
        contacts = []
        for c in raw_contacts:
            try:
                commits = []
                for cm in c.get("commitments", []):
                    due_iso = cm["due"].strftime("%Y-%m-%d") if cm.get("due") else None
                    commits.append({"text": cm["text"], "due": due_iso})
                contacts.append({
                    "name": c.get("name", "(unnamed)"),
                    "company": c.get("company", ""),
                    "type": c.get("type", ""),
                    "last_touch": c.get("last_touch"),
                    "cadence": c.get("cadence"),
                    "health": c.get("health"),
                    "days_since": c.get("days_since"),
                    "commitments": commits,
                    "file": c.get("file", ""),
                })
            except (KeyError, AttributeError, TypeError, ValueError) as e:
                # The name is read behind an isinstance check, not with a bare
                # `c.get(...)`. That call is the SAME operation that raises for
                # a record which is not a mapping at all, so the handler raised
                # a second AttributeError out of itself, the broad `except`
                # below caught THAT, and one non-mapping record set
                # `result["failed"]` and returned the empty skeleton. The
                # comment at the top of this loop promises the opposite: "A bad
                # contact is now dropped alone, and named." A handler must not
                # be able to fail in the way it exists to survive.
                name = c.get("name", "?") if isinstance(c, dict) else "?"
                print(f"[generate-dashboard] skipping malformed contact "
                      f"{name!r}: {e}", file=sys.stderr)

        result["contacts"] = contacts
        result["total"] = len(contacts)
        for c in contacts:
            result[health_bucket(c)].append(c)
            for commit in c.get("commitments", []):
                due = commit.get("due")
                if due:
                    try:
                        due_date = date.fromisoformat(due)
                        if due_date <= _today() + timedelta(days=7):
                            result["commitments_due"].append({
                                "name": c["name"],
                                "company": c.get("company", ""),
                                "text": commit["text"],
                                "due": due,
                                "overdue": due_date < _today(),
                            })
                    except ValueError:
                        pass
    except Exception as e:
        print(f"Warning: CRM health collection failed: {e}", file=sys.stderr)
        # Recorded, not just printed. stderr scrolls past; the PAGE is what the
        # CEO reads, and until this flag existed the page could not tell a
        # failed scan from a quiet morning. The tiles and the radar read it.
        result["failed"] = f"{type(e).__name__}: {e}"
    return result


def collect_pipeline():
    """Parse pipeline.md for deals, investors, partnerships, won."""
    # Resolved once.
    pipeline = pipeline_file()
    content = read_file(pipeline)
    result = {
        "deals": [], "investors": [], "partnerships": [], "won": [],
        "stages": {}, "off_stages": {}, "total_deals": 0, "total_investors": 0,
        "total_partnerships": 0, "total_won": 0,
        "total_value": 0, "weighted_value": 0,
        "top_deals": [], "source_read": False,
    }
    if not content:
        return result
    result["source_read"] = True

    # Stage probability mapping (canonical stages)
    stage_prob = {
        "Lead": 0.05, "Qualified": 0.15, "Demo/POC": 0.30,
        "Proposal": 0.50, "Negotiation": 0.75, "Won": 1.0,
    }

    # Active Deals table
    deals = parse_md_table(content, r"##\s*Active Deals", source=str(pipeline))
    result["deals"] = deals
    result["total_deals"] = len(deals)

    total_value = 0
    weighted_value = 0
    deal_weighted = []

    for d in deals:
        stage = d.get("Stage", "Unknown").strip()
        result["stages"][stage] = result["stages"].get(stage, 0) + 1

        val = parse_money(d.get("Est. Value", ""),
                          where=f"{pipeline} deal {d.get('Company', '?')!r}")
        total_value += val

        # A non-canonical stage is weighted at 5% and drawn under 'Other', and named.
        if stage not in stage_prob:
            result["off_stages"][stage] = result["off_stages"].get(stage, 0) + 1
            print(f"  Warning: deal {d.get('Company', '?')!r} has stage {stage!r}, "
                  f"which is not a canonical stage; weighted at 5% and drawn "
                  f"under 'Other'", file=sys.stderr)

        prob = stage_prob.get(stage, 0.05)
        w_val = val * prob
        weighted_value += w_val
        # Kept on the row, so the deal monitor and the action block can rank
        # the late deals by what they weigh rather than by how old they are.
        d["_weighted"] = w_val
        deal_weighted.append((d, w_val))

    result["total_value"] = total_value
    result["weighted_value"] = weighted_value

    # Top 3 deals by weighted value
    deal_weighted.sort(key=lambda x: -x[1])
    result["top_deals"] = [(d, w) for d, w in deal_weighted[:3]]

    # Investor Conversations
    investors = parse_md_table(content, r"##\s*Investor Conversations", source=str(pipeline))
    result["investors"] = investors
    result["total_investors"] = len(investors)

    # Partnership Discussions
    partnerships = parse_md_table(content, r"##\s*Partnership Discussions", source=str(pipeline))
    result["partnerships"] = partnerships
    result["total_partnerships"] = len(partnerships)

    # Won / Closed
    won = parse_md_table(content, r"##\s*Won\s*/\s*Closed", source=str(pipeline))
    result["won"] = won
    result["total_won"] = len(won)

    return result


# Decisions from the business threads: the window is today and the days before
# it, inclusive, DECISION_WINDOW_DAYS in all. `thread.py log --decision` writes
# each one as `- YYYY-MM-DD - text` under `## Decisions`.
DECISION_WINDOW_DAYS = 7
_DECISIONS_HEADING_RE = re.compile(r"^## Decisions[ \t]*$", re.MULTILINE)
_DECISION_LINE_RE = re.compile(r"^-\s+(\d{4}-\d{2}-\d{2})\s+-\s+(.+?)\s*$")


def threads_root() -> Path:
    """The threads root, resolved as `scripts/thread.py` resolves it."""
    return data_path("threads")


def _decision_lines(body):
    """(date, text) for every dated line under the body's `## Decisions` heading."""
    match = _DECISIONS_HEADING_RE.search(body)
    if not match:
        return []
    rest = body[match.end():]
    next_h2 = re.search(r"^## ", rest, flags=re.MULTILINE)
    section = rest[: next_h2.start()] if next_h2 else rest
    out = []
    for line in section.splitlines():
        m = _DECISION_LINE_RE.match(line.strip())
        if not m:
            continue
        try:
            out.append((date.fromisoformat(m.group(1)), m.group(2)))
        except ValueError:
            continue
    return out


def collect_decisions():
    """Every business-thread decision dated within the last DECISION_WINDOW_DAYS days.

    A thread file that raises is skipped and named on stderr; the dashboard
    never fails over one. An unresolvable threads root is recorded in `failed`.
    """
    result = {"decisions": [], "threads_read": 0, "skipped": 0, "failed": ""}
    today = _today()
    start = today - timedelta(days=DECISION_WINDOW_DAYS - 1)
    try:
        dirs = thread_dirs(threads_root())
    except (DataPathError, OSError, ValueError) as e:
        print(f"Warning: thread directories unresolvable: {e}", file=sys.stderr)
        result["failed"] = f"{type(e).__name__}: {e}"
        return result
    for type_, directory in dirs:
        if type_ != "business":
            continue
        for f in sorted(directory.glob("*.md")):
            try:
                thread = parse_thread_file(f)
            except (ValueError, OSError, UnicodeDecodeError) as e:
                print(f"[generate-dashboard] skipping thread {f}: {e}", file=sys.stderr)
                result["skipped"] += 1
                continue
            if thread.type != "business":
                continue
            result["threads_read"] += 1
            for day, text in _decision_lines(thread.body):
                if start <= day <= today:
                    result["decisions"].append(
                        {"date": day.isoformat(), "text": text, "thread": thread.title})
    result["decisions"].sort(key=lambda d: d["date"], reverse=True)
    return result


_MONEY_RE = re.compile(r"^~?\$?\s*([0-9]+(?:\.[0-9]+)?)\s*([kmb])?$", re.IGNORECASE)
_MONEY_SCALE = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}


def parse_money(raw, where="pipeline"):
    """A deal value in whole units. Unparseable is 0 AND a warning.

    Accepts `$1.5M`, `2.5m`, `~500000` and `500k`. An unreadable value is 0,
    because inventing a number is worse, and it is named on stderr.
    """
    text = str(raw or "").replace(",", "").strip()
    if not text:
        return 0
    m = _MONEY_RE.match(text)
    if not m:
        print(f"  Warning: cannot read value {raw!r} in {where}; counted as 0",
              file=sys.stderr)
        return 0
    amount = float(m.group(1)) * _MONEY_SCALE.get((m.group(2) or "").lower(), 1)
    return int(amount)


def _as_int_or_count(value):
    """A count from a field whose shape the producer never promised.

    `odin-cadence.py --json` never promised a shape: a list is counted, a
    number is used, anything else is None (rendered as "-").
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, (list, tuple, set, dict)):
        return len(value)
    return None


def _parse_clock(raw_time):
    """A wall clock from a Time cell, or None when there isn't one.

    Accepts `9:30` and `9:30 AM` as well as `09:30`.
    """
    if not raw_time:
        return None
    m = re.match(r"\s*(\d{1,2}):(\d{2})\s*([APap][Mm])?", raw_time)
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    meridiem = (m.group(3) or "").lower()
    if meridiem == "pm" and hour != 12:
        hour += 12
    elif meridiem == "am" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return time(hour, minute)


# A sync file older than this is reported as stale rather than read as fact.
# `/prime` has flagged these same two paths RED at 48 hours, under the literal
# label "SYNC STALE", since before this script existed.
SYNC_STALE_HOURS = 48


def sync_age_hours(sync_time):
    """Hours since a `> Synced: YYYY-MM-DD HH:MM [(Zone)]` stamp, or None.

    `sync-exchange` writes that stamp at the top of both files it produces.

    Returns None when the stamp is missing or unreadable, which the callers
    render as "age unknown" rather than as fresh. A stamp that cannot be read is
    not evidence of freshness.
    """
    if not sync_time:
        return None
    m = re.match(r"\s*(\d{4}-\d{2}-\d{2})[ T](\d{2}):(\d{2})", str(sync_time))
    if not m:
        return None
    try:
        stamped = datetime(
            *(int(p) for p in m.group(1).split("-")),
            int(m.group(2)), int(m.group(3)), tzinfo=get_default_tz(),
        )
    except ValueError:
        # The regex matches the shape of a timestamp, not a real one.
        return None
    return (_now() - stamped).total_seconds() / 3600.0


def _is_block(row):
    """A calendar row with no place and no link: one of the operator's own blocks.

    `upcoming.md` writes "-" in Location for an entry with neither. It is the
    only signal the sync writes on the table row, so this is the whole rule.
    """
    return _md_plain(row.get("Location", "")).strip() in ("", "-")


def _calendar_day(section):
    """The rows of one day's table, time-sorted, cancelled entries left out."""
    rows = []
    for m in parse_md_table(section, source=str(calendar_file())):
        if _md_plain(m.get("Subject", "")).lower().startswith(("canceled:", "cancelled:")):
            continue
        raw_time = m.get("Time", "").strip()
        clock = _parse_clock(raw_time)
        if clock is None:
            # Kept and flagged, never dropped in silence. This is the one
            # panel where an absent row is the worst outcome: a meeting the
            # CEO does not know about costs more than a row that reads
            # oddly. The unparsed text stays in the cell so it is visible.
            print(f"[generate-dashboard] calendar row kept with an "
                  f"unparsed Time {raw_time!r}", file=sys.stderr)
            m["_block"] = _is_block(m)
            rows.append(m)
            continue
        m["Time"] = clock.strftime("%H:%M")
        m["_block"] = _is_block(m)
        rows.append(m)
    rows.sort(key=lambda m: m.get("Time", ""))
    return rows


def collect_calendar():
    """Parse upcoming.md: today's meetings and blocks, and the next working day.

    The next working day is the first later date in the file that holds at
    least one meeting (not a block), so a weekend that is one block a day is
    skipped and Monday is what a Friday shows.
    """
    content = read_file(calendar_file())
    result = {"meetings": [], "sync_time": "", "date_str": _today().strftime("%Y-%m-%d"),
              "source_read": False, "age_hours": None, "next_day": None}

    if not content:
        # Unread, not empty: the Today panel says the source was not read.
        return result
    result["source_read"] = True

    # Extract sync time
    sync_match = re.search(r"Synced:\s*(.+)", content)
    if sync_match:
        result["sync_time"] = sync_match.group(1).strip()
        result["age_hours"] = sync_age_hours(result["sync_time"])

    # NO conversion: `upcoming.md` is already local (sync-exchange writes local
    # dates and times), so today's meetings are the rows under today's header.
    days = []
    for sec in re.finditer(r"##\s*(\d{4}-\d{2}-\d{2})", content):
        try:
            section_date = date.fromisoformat(sec.group(1))
        except ValueError:
            continue
        rest = content[sec.start():]
        nxt = re.search(r"\n##\s*\d{4}-\d{2}-\d{2}", rest[3:])
        days.append((section_date, rest[:nxt.start() + 3] if nxt else rest))

    for section_date, section in sorted(days, key=lambda pair: pair[0]):
        if section_date == _today():
            result["meetings"] = _calendar_day(section)
        elif section_date > _today() and result["next_day"] is None:
            rows = _calendar_day(section)
            if any(not m["_block"] for m in rows):
                result["next_day"] = {"date": section_date, "rows": rows}
    return result


def collect_emails():
    """Parse inbox-latest.md for email summary."""
    content = read_file(email_file())
    result = {"emails": [], "sync_time": "", "count": 0,
              "source_read": False, "age_hours": None}

    if not content:
        # Same rule as the calendar beside it: an unread source is not an empty
        # inbox. "No recent emails" used to be printed either way.
        return result
    result["source_read"] = True

    sync_match = re.search(r"Synced:\s*(.+)", content)
    if sync_match:
        result["sync_time"] = sync_match.group(1).strip()
        result["age_hours"] = sync_age_hours(result["sync_time"])

    count_match = re.search(r"Count:\s*(\d+)", content)
    if count_match:
        result["count"] = int(count_match.group(1))

    emails = parse_md_table(content, source=str(email_file()))
    result["emails"] = emails
    return result


def _strip_md(text):
    """A table cell or bold line without its `**` emphasis."""
    return re.sub(r"\*\*", "", str(text or "")).strip()


def collect_strategy():
    """The heading, the live go-to-market phase and the stated indicators.

    All three come from the `strategy` record; anything it does not state is
    left empty, and the panel shows "not set" rather than a stale literal.
    """
    content = read_file(strategy_file())
    result = {"heading": "", "phase": "", "indicators": []}

    if not content:
        return result

    lines = content.split("\n")

    # Heading: the first bold line under "## Current Focus Period".
    in_focus = False
    for line in lines:
        if re.match(r"##(?!#)", line.strip()):
            in_focus = bool(re.match(r"##\s*Current Focus", line.strip(), re.IGNORECASE))
            continue
        if in_focus:
            m = re.match(r"\*\*(.+?)\*\*\s*$", line.strip())
            if m:
                result["heading"] = m.group(1).strip()
                break

    # Phase: the first go-to-market row whose timeline says it is live.
    for row in parse_md_table(content, r"##\s*Go-to-Market", source=str(strategy_file())):
        timeline = _strip_md(row.get("Timeline", ""))
        if re.search(r"\b(live|active)\b", timeline, re.IGNORECASE):
            phase = _strip_md(row.get("Phase", ""))
            region = _strip_md(row.get("Region", ""))
            result["phase"] = f"{phase}: {region} ({timeline})" if region else phase
            break

    # Indicators: the bullets under the "Indicators that confirm" line.
    in_ind = False
    for line in lines:
        stripped = line.strip()
        if re.search(r"Indicators that confirm", stripped, re.IGNORECASE):
            in_ind = True
            continue
        if not in_ind:
            continue
        if stripped.startswith("- "):
            result["indicators"].append(_strip_md(stripped[2:]))
        elif stripped and result["indicators"]:
            break
    return result


# Every figure section 06 renders, with the pattern that finds it in
# current-data.md. No figure is written in this file: the engine is public, and
# a default here is the operator's number on every clone (HOS-165).
_METRIC_PATTERNS = {
    "headcount": r"Headcount.*?(\d+\+?)",
    "hiring_target": r"Hiring target.*?\|\s*~?(\d+)",
    "dpi_tam_2030": r"Global market \(2030\)\s*\|\s*\*{0,2}(\$[\d.]+[KMB])",
    "cagr": r"Global market \(2030\)\s*\|[^|]*\|\s*\*{0,2}([\d.]+%)",
    # The home-region row's label is the company's own wording, so a data
    # repository may name its own pattern (`FIGURE_PATTERNS_FILE`).
    "cis_2030": r"Home[- ]region market[^|]*\|[^|]*?(\$[\d.]+[KMB])\s*\|",
    # `exited`, not a bare `(\d+) countries`. The loose form matched the
    # country count in the headcount row, thirty lines earlier in the file,
    # and would have printed that under the label "Incumbent Vacuum" - a NEW
    # wrong number introduced by the fix for a stale one. Caught by running
    # the pattern against the real file before shipping it.
    "predecessor_vacuum_countries": r"exited\s+(\d+)\s+countries",
}

#: A JSON object in the data repository's config directory mapping a figure
#: name above to the pattern that finds it in the company's own current-data.md,
#: in place of the default. Absent, the defaults stand.
FIGURE_PATTERNS_FILE = "dashboard-figure-patterns.json"


def metric_patterns() -> dict[str, str]:
    """`_METRIC_PATTERNS`, with the data repository's own patterns laid over it."""
    patterns = dict(_METRIC_PATTERNS)
    try:
        path = get_data_config_dir() / FIGURE_PATTERNS_FILE
        own = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return patterns
    except (OSError, UnicodeError, json.JSONDecodeError, DataPathError) as exc:
        print(f"  Warning: {FIGURE_PATTERNS_FILE} unreadable ({exc}); default patterns used",
              file=sys.stderr)
        return patterns
    if not isinstance(own, dict):
        print(f"  Warning: {FIGURE_PATTERNS_FILE} is not a JSON object; ignored", file=sys.stderr)
        return patterns
    for field, pattern in own.items():
        if field in patterns and isinstance(pattern, str):
            try:
                re.compile(pattern)
            except re.error as exc:
                print(f"  Warning: {FIGURE_PATTERNS_FILE} pattern for {field} does not compile "
                      f"({exc}); default kept", file=sys.stderr)
                continue
            patterns[field] = pattern
    return patterns


#: Every figure the page reads. The two with no pattern come only from the
#: readings record: `mea_2030` and `modules_live`.
_METRIC_FIELDS = (*_METRIC_PATTERNS, "mea_2030", "modules_live")

#: What the page shows for a figure nobody supplied. Never a number.
UNKNOWN_FIGURE = "n/a"


def metric_readings_file() -> Path:
    """The private record of figure readings, beside current-data.md.

    It holds the last known reading of each figure in `_METRIC_FIELDS`, as a
    JSON object of strings, and is the only source of the two figures
    current-data.md cannot answer. A public clone has none, and the page then
    says each figure is unknown rather than showing somebody's.
    """
    return data_path("dashboard-figures")


def collect_metrics():
    """The figures section 06 draws, read from current-data.md where they exist.

    Three layers, the later one winning: `UNKNOWN_FIGURE`, then the readings
    record (`metric_readings_file`), then current-data.md. No figure is written
    in this public file. A figure current-data.md does not answer is named on
    stderr, with the reading shown instead.

    `mea_2030` has no pattern on purpose. Its row lives in the geography table,
    whose cells carry a bare amount with no magnitude where the global table
    writes one, and that table states no unit anywhere. Extracting it would
    render a unitless figure under the label "MEA 2030". The page will not
    guess a unit its source does not state. `modules_live` appears nowhere in
    current-data.md.
    """
    result = dict.fromkeys(_METRIC_FIELDS, UNKNOWN_FIGURE)

    readings_path = metric_readings_file()
    try:
        readings = json.loads(readings_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        readings = {}
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        print(f"  Warning: {readings_path.name} unreadable ({exc}); "
              f"figures it holds show as {UNKNOWN_FIGURE!r}", file=sys.stderr)
        readings = {}
    if not isinstance(readings, dict):
        print(f"  Warning: {readings_path.name} is not a JSON object; ignored",
              file=sys.stderr)
        readings = {}
    for field in _METRIC_FIELDS:
        value = readings.get(field)
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            result[field] = str(value)

    # Resolved once.
    metrics = metrics_file()
    content = read_file(metrics)
    if not content:
        return result

    for field, pattern in metric_patterns().items():
        m = re.search(pattern, content)
        if m:
            result[field] = m.group(1)
        else:
            print(f"  Warning: {field} not found in {metrics.name}; "
                  f"showing the reading {result[field]!r}",
                  file=sys.stderr)

    return result


def _edited(path):
    """The date a file was last written, from its modification time; None when unreadable."""
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=get_default_tz()).date()
    except OSError as exc:
        print(f"  Warning: {path.name} has no readable modification time ({exc})",
              file=sys.stderr)
        return None


def _freshness_band(age):
    return "green" if age <= 7 else ("yellow" if age <= 14 else "red")


def collect_freshness():
    """Check freshness markers on the records the page reads.

    Each entry carries `label` (how the page names it), the `Last verified`
    date and its age, and `edited`, the file's own modification date, so a
    record edited after its last check says so.
    """
    files_to_check = [
        # The helpers above: each file has its own registry name, so no single
        # directory addresses all of them.
        ("pipeline.md", "pipeline", pipeline_file()),
        ("current-data.md", "current data", metrics_file()),
        ("strategy.md", "strategy", strategy_file()),
        ("people.md", "people", get_people_file()),
        ("hiring-pipeline.md", "hiring", hiring_file()),
    ]
    result = []
    for name, label, path in files_to_check:
        if not path.exists():
            result.append({"name": name, "label": label, "date": None, "age": None,
                           "health": "red", "edited": None, "missing": True})
            continue
        edited = _edited(path)
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            # One unreadable file degrades one row, never the whole run.
            print(f"  Warning: {name} is unreadable ({exc})", file=sys.stderr)
            result.append({"name": name, "label": label, "date": None, "age": None,
                           "health": "gray", "edited": edited})
            continue
        entry = {"name": name, "label": label, "edited": edited}
        match = re.search(r"Last verified:\s*(\d{4}-\d{2}-\d{2})", content)
        if match:
            date_str = match.group(1)
            try:
                verified = date.fromisoformat(date_str)
            except ValueError:
                # The regex matches the shape of a date; an impossible one degrades one row.
                print(f"  Warning: {name} has an impossible "
                      f"'Last verified: {date_str}'", file=sys.stderr)
                result.append({**entry, "date": date_str, "age": None, "health": "gray"})
                continue
            age = (_today() - verified).days
            result.append({**entry, "date": date_str, "age": age, "health": _freshness_band(age)})
        else:
            result.append({**entry, "date": None, "age": None, "health": "gray"})

    # The market figures record is not tracked here (HOS-573): `collect_metrics`,
    # its only reader, has no caller, so a missing file was a permanent red line
    # for a record nothing on the page reads. Track it again when section 06 is drawn.
    return result


def _no_date_text(record, otherwise="no check date"):
    """What a freshness row without a date says: "file missing" when the file is
    not there, else `otherwise`."""
    return "file missing" if record.get("missing") else otherwise


def freshness_summary(freshness) -> str:
    """One line naming every band that is not green.

    `collect_freshness` returns four health values; "all current" means all
    green, never merely no red. A function so a test can call what runs.
    """
    stale = sum(1 for f in freshness if f["health"] == "red")
    ageing = sum(1 for f in freshness if f["health"] == "yellow")
    unmarked = sum(1 for f in freshness if f["health"] == "gray")
    if not (stale or ageing or unmarked):
        return f"all {len(freshness)} files current"
    parts = []
    if stale:
        parts.append(f"{stale} stale")
    if ageing:
        parts.append(f"{ageing} ageing")
    if unmarked:
        parts.append(f"{unmarked} with no readable marker")
    return f"{', '.join(parts)} of {len(freshness)} files"


def collect_hiring():
    """Parse hiring-pipeline.md for open roles and urgency."""
    # Resolved once, for the four uses below; see `collect_pipeline`.
    hiring = hiring_file()
    content = read_file(hiring)
    # `available` is False when the list could not be read; the Hiring tab and
    # the strip both read it, so neither prints "0 open" for a missing list.
    result = {"p1": [], "p2": [], "p3": [], "urgent": [], "total": 0, "available": bool(content)}

    if not content:
        return result

    # Parse tables for each priority section
    p1 = parse_md_table(content, r"###\s*P1", source=str(hiring))
    p2 = parse_md_table(content, r"###\s*P2", source=str(hiring))
    p3 = parse_md_table(content, r"###\s*P3", source=str(hiring))

    result["p1"] = p1
    result["p2"] = p2
    result["p3"] = p3
    result["total"] = len(p1) + len(p2) + len(p3)

    # Find URGENT roles
    for role in p1 + p2 + p3:
        status = role.get("Status", "") + " " + role.get("Notes", "")
        if "URGENT" in status.upper():
            result["urgent"].append(role)

    return result


def collect_content_cadence():
    """The newsletter's last issue and the LinkedIn pieces published this week.

    LinkedIn counts PUBLISHED pieces only: one folder per piece under the
    archive's `posts/` and `articles/`, each named `YYYY-MM-DD_...` by
    `scripts/linkedin-archive.py` on the day it went live. Drafts are not
    counted, and neither is a file merely touched this week.
    """
    result = {
        "newsletter_days": None, "newsletter_status": "NO DATA",
        "newsletter_last": None,
        "linkedin_count_week": 0, "linkedin_status": "NO DATA",
    }

    # Newsletter: check most recent dated directory in `newsletters`
    if newsletters_dir().exists():
        dated_dirs = []
        for d in newsletters_dir().iterdir():
            if d.is_dir() and re.match(r"\d{4}-\d{2}-\d{2}", d.name):
                try:
                    dt = date.fromisoformat(d.name)
                    dated_dirs.append(dt)
                except ValueError:
                    pass
        if dated_dirs:
            latest = max(dated_dirs)
            days_since = (_today() - latest).days
            result["newsletter_days"] = days_since
            result["newsletter_last"] = latest.strftime("%Y-%m-%d")
            result["newsletter_status"] = "ON TRACK" if days_since <= 7 else "BEHIND"

    week_ago = _today() - timedelta(days=LINKEDIN_WINDOW_DAYS)
    archive = linkedin_archive_dir()
    if archive.exists():
        published = 0
        for kind in ("posts", "articles"):
            home = archive / kind
            if not home.is_dir():
                continue
            for piece in home.iterdir():
                m = re.match(r"(\d{4}-\d{2}-\d{2})_", piece.name)
                if not (piece.is_dir() and m):
                    continue
                try:
                    if date.fromisoformat(m.group(1)) >= week_ago:
                        published += 1
                except ValueError:
                    print(f"[generate-dashboard] LinkedIn archive folder {piece.name!r} "
                          f"has an impossible date; not counted", file=sys.stderr)
        result["linkedin_count_week"] = published
        result["linkedin_status"] = "ON TRACK" if published >= LINKEDIN_TARGET else "BEHIND"
    return result


#: The LinkedIn rhythm the Content tile measures against: pieces a week.
LINKEDIN_TARGET = 2
LINKEDIN_WINDOW_DAYS = 7


# ============================================================
# Promises recorded in the contact cards
# ============================================================
# The cards hold open checkbox lines under "## Active Commitments" with no field
# saying who owes whom. The page sorts each line by its own wording, and a line
# that says neither stays in the "does not say" count rather than being guessed.
@functools.cache
def _own_subject_re():
    """A line opening with the operator's own side: the company's short name, the
    operator's first name (both from operator.yaml), "CEO" or "we"."""
    who = get_operator()
    first = "" if who.get("slug") in ("", "operator") else str(who.get("name") or "").split(" ")[0]
    names = [re.escape(n) for n in (_CO_SHORT, first) if n] + ["CEO", "we"]
    return re.compile(r"^(?:" + "|".join(names) + r")\b(?:'s)?(?:\s+side)?\s*[:,]?\s*"
                      r"(?:to\s+|owns?\s*[:,]?\s*)?", re.IGNORECASE)

_WAIT_RE = re.compile(r"^(?:wait(?:ing)?\s+for|await(?:ing)?)\s+", re.IGNORECASE)
#: Up to four words before "to"; each must open with a capital in any script,
#: which `_capitalised` checks, since `re` has no Unicode upper-case class.
_OTHER_SUBJECT_RE = re.compile(r"^([^\W\d_][\w.&'-]*(?:\s+[^\W\d_&][\w.&'-]*|\s+&){0,3})\s+to\s+(?=\w)")


def _capitalised(subject):
    return all(w == "&" or w[0].isupper() for w in subject.split())
#: Verbs that open a line the operator's side has to do.
_OWE_VERBS = (
    "send", "share", "sign", "countersign", "return", "prepare", "deliver", "provide",
    "introduce", "schedule", "propose", "onboard", "book", "draft", "reply", "respond",
    "lead", "brief", "arrange", "set up", "submit", "follow up", "follow-up", "invite",
    "present", "offer",
)
_OWE_VERB_RE = re.compile(r"^(?:" + "|".join(re.escape(v) for v in _OWE_VERBS) + r")\b",
                          re.IGNORECASE)
PROMISE_CHARS = 220


def _sentence_case(text):
    text = text.strip(" .;:,-")
    return text[:1].upper() + text[1:] if text else text


def _clip(text, limit=PROMISE_CHARS):
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:") + "..."


def _subject_is_contact(subject, contact):
    """The line's subject is the card's person or company, as a whole name: the full
    name, the first or the last name alone, or the company. A shared word such as
    "Telecom" is not enough."""
    said = _name_words(subject)
    person = _name_words(contact.get("name"))
    if said and said in (person, person[:1], person[-1:]):
        return True
    return _same_company(subject, contact.get("company"))


def promise_side(text, contact):
    """("owe" | "owed" | None, the line with its subject taken off)."""
    plain = re.sub(r"\(due:\s*\d{4}-\d{2}-\d{2}\)", "", _md_plain(text)).strip()
    m = _WAIT_RE.match(plain)
    if m:
        return "owed", _sentence_case(plain[m.end():])
    m = _own_subject_re().match(plain)
    if m and m.end() > 0:
        return "owe", _sentence_case(plain[m.end():])
    m = _OTHER_SUBJECT_RE.match(plain)
    if m and _capitalised(m.group(1)) and _subject_is_contact(m.group(1), contact):
        return "owed", _sentence_case(plain[m.end():])
    if _OWE_VERB_RE.match(plain):
        return "owe", _sentence_case(plain)
    return None, plain


def collect_promises(crm):
    """Every open commitment in the contact cards, sorted into who owes whom."""
    result = {"owe": [], "owed": [], "unclear": 0, "dated": 0, "failed": crm.get("failed", "")}
    for c in crm.get("contacts", []):
        for cm in c.get("commitments", []):
            side, text = promise_side(cm.get("text", ""), c)
            if cm.get("due"):
                result["dated"] += 1
            if side is None:
                result["unclear"] += 1
                continue
            result[side].append({"name": c.get("name", ""), "company": c.get("company", ""),
                                 "type": c.get("type", ""), "days_since": c.get("days_since"),
                                 "text": _clip(text), "due": cm.get("due")})
    return result


# ============================================================
# Decisions waiting elsewhere: mail review, approval queue, tracker
# ============================================================
_SWEEP_RE = re.compile(r"^sweep-actions-(\d{4}-\d{2}-\d{2})\.json$")

#: The mail actions that count as replies. Contract read from the writer's
#: source on 2026-12-05 (HOS-483): `cmd_propose` in scripts/email-sweep.py copies
#: each proposed action's `type` verbatim, and its `TYPE_TIERS` names the two
#: reply types `send_reply` and `send_reply_all` (beside `send_forward` and
#: `send_new`, which are not replies); the /email-intel digest format lists the
#: same strings. The reader counted `reply`, which that writer never writes, so
#: the page said no replies were waiting when some were. `reply` stays accepted
#: for any older record that carries it.
REPLY_TYPES = frozenset({"send_reply", "send_reply_all", "reply"})


def collect_mail_actions():
    """The newest mail review's actions still at `proposed`, P1 first.

    `available` is False when the review store is missing or the file cannot be
    read, which the page shows as "not available", never as zero.
    """
    result = {"available": False, "date": None, "proposed": [], "replies": 0}
    try:
        home = mail_review_dir()
        files = sorted((m.group(1), p) for p in home.iterdir()
                       if (m := _SWEEP_RE.match(p.name)))
    except (DataPathError, OSError) as exc:
        print(f"[generate-dashboard] mail review store unreadable ({exc})", file=sys.stderr)
        return result
    if not files:
        return result
    day, path = files[-1]
    try:
        actions = json.loads(path.read_text(encoding="utf-8")).get("actions")
    except (OSError, UnicodeError, json.JSONDecodeError, AttributeError) as exc:
        print(f"[generate-dashboard] {path.name} unreadable ({exc})", file=sys.stderr)
        return result
    if not isinstance(actions, list):
        print(f"[generate-dashboard] {path.name} holds no action list", file=sys.stderr)
        return result
    proposed = [a for a in actions if isinstance(a, dict) and a.get("status") == "proposed"]
    proposed.sort(key=lambda a: str(a.get("priority") or "P9"))
    result.update(available=True, date=day, proposed=proposed,
                  # A type that is not a string (a list, a dict) is not a reply;
                  # testing it against the set unchecked would raise TypeError.
                  replies=sum(1 for a in proposed
                              if isinstance(a.get("type"), str) and a["type"] in REPLY_TYPES))
    return result


def collect_approvals():
    """Action Queue cards waiting for the operator's approve or dismiss.

    A missing queue file is "not available", never zero: the page cannot tell a
    queue with no cards from a queue it cannot find.
    """
    result = {"available": False, "cards": []}
    try:
        from scripts.record_readers.sources.action_queue import queue_path
        from scripts.utils.workspace import get_data_root
        path = queue_path(get_data_root(), create=False)
        if not path.is_file():
            print(f"[generate-dashboard] action queue file not found ({path.name})", file=sys.stderr)
            return result
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ImportError, DataPathError, OSError, UnicodeError, json.JSONDecodeError) as exc:
        print(f"[generate-dashboard] action queue unreadable ({exc})", file=sys.stderr)
        return result
    cards = data.get("actions") if isinstance(data, dict) else None
    if not isinstance(cards, list):
        print("[generate-dashboard] action queue holds no card list", file=sys.stderr)
        return result
    result["available"] = True
    result["cards"] = sorted((c for c in cards if isinstance(c, dict) and c.get("status") == "pending"),
                             key=lambda c: str(c.get("created_at") or ""))
    return result


#: The tracker project whose untriaged issues the page lists.
TRACKER_PROJECT = "HOS"
#: The --limit the backlog list asks for; lific answers at most this many.
#: MEASURED 2026-12-11, lific 3.0.0 (the list cap recorded beside
#: LIFIC_MIN_VERSION in scripts/audit-rotation.py); not measured on 2.11.1.
TRACKER_LIST_CAP = 500


def _foreign_tracker(config):
    """(panel note, reason) when the tracker `config` names is not this data
    folder's, or ("", "") when it is.

    The `lific` CLI reads its user config whatever HEADING_OS_DATA says, so a
    demo data folder used to show the operator's live backlog (HOS-483,
    MEASURED 2026-12-05: an empty scratch folder read 1 live issue). The
    installer places a data repository's tracker database beside its
    `runtime:lific/state` (`database_path` in scripts/utils/install_lific.py);
    the tracker is read only when the config's `[database] path` is that file.
    Any doubt answers "not this folder's": a missing read is a quiet panel,
    another folder's issues on screen are not. The comparison is
    `tracker_config_problem` of scripts/utils/dossier.py, shared with the
    audit rotation, which refuses a `~` or relative path (HOS-595 review,
    round 25).
    """
    from scripts.utils.dossier import tracker_config_problem

    try:
        here = data_path("runtime:lific/state").parent / "lific.db"
    except DataPathError as exc:
        return "tracker: not read (demo data folder)", f"this data folder places no tracker ({exc})"
    # The helper raises on a config it cannot read or parse, or a path it
    # cannot resolve; the handler sits here, at the call site (K008, HOS-595
    # review, round 28).
    try:
        why = tracker_config_problem(config, here)
    except (OSError, ValueError, RecursionError, RuntimeError) as exc:
        return "tracker: not read (its config cannot be read)", f"{config}: {exc}"
    if why is None:
        return "", ""
    return "tracker: not read (demo data folder)", f"{why} (this data folder's tracker)"


def collect_tracker():
    """The tracker's issues at `backlog`: captured, waiting for the operator's triage.

    Read through the `lific` CLI, read-only, as `scripts/lific-board.py` reads
    it. No binary, a failed call or output that is not a list is "not available".
    The 08:00 timer's unit sets no PATH, so the installer's own address
    (`install_lific.binary_path`) is tried when PATH does not name one.
    """
    result = {"available": False, "issues": [], "note": ""}
    from scripts.utils.install_lific import binary_path, config_path
    lific = shutil.which("lific")
    if lific is None and binary_path(Path.home()).is_file():
        lific = str(binary_path(Path.home()))
    if lific is None:
        print("[generate-dashboard] lific not found; tracker not read", file=sys.stderr)
        return result
    config = config_path(Path.home())
    note, why = _foreign_tracker(config)
    if note:
        print(f"[generate-dashboard] {note}: {why}", file=sys.stderr)
        result["note"] = note
        return result
    try:
        proc = subprocess.run([lific, "--config", str(config), "issue", "list", "-p", TRACKER_PROJECT, "-s", "backlog",
                               "--limit", str(TRACKER_LIST_CAP), "--json"],
                              capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"[generate-dashboard] lific issue list failed ({exc})", file=sys.stderr)
        return result
    if proc.returncode != 0:
        print(f"[generate-dashboard] lific issue list exited {proc.returncode}: "
              f"{proc.stderr.strip()[:200]}", file=sys.stderr)
        return result
    try:
        issues = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        print(f"[generate-dashboard] lific issue list output is not JSON ({exc})", file=sys.stderr)
        return result
    if not isinstance(issues, list):
        return result
    result["available"] = True
    result["issues"] = sorted((i for i in issues if isinstance(i, dict)),
                              key=lambda i: str(i.get("identifier") or ""))
    # A list at the cap holds at least that many, as `_shown_count` of
    # scripts/lific-board.py marks it (HOS-595 review, round 28).
    result["capped"] = len(issues) >= TRACKER_LIST_CAP
    return result


def tracker_count(tracker: dict, n: int | None = None) -> str:
    """How many tracker issues to show: `n` (default: all read), with "+" when the list hit its cap.

    HOS-598: every place the page or the console shows the count reads it here,
    so a list cut at TRACKER_LIST_CAP never shows as an exact number.
    """
    shown = len(tracker.get("issues", [])) if n is None else n
    return f"{shown}+" if tracker.get("capped") else str(shown)


def collect_capture_payoff():
    """R10: daily /zk capture payoff. Counts signals captured in the last 7 days
    (knowledge notes + Odin episodes) and surfaces whether an episode cluster is
    ripe to promote to an Odin principle (reusing odin-cadence.py). Gives the
    weekly capture loop a DAILY surface so /zk capture visibly pays off.

    Degrades to {"available": False} when there is no Odin brain (e.g. a public
    clone with no data repository), so the panel hides rather than erroring."""
    if not odin_brain_dir().exists():
        return {"available": False}

    cutoff = _today() - timedelta(days=7)

    def _recent(md_path):
        try:
            fm, _ = _parse_fm(md_path.read_text(encoding="utf-8"), source=str(md_path))
        except (OSError, UnicodeError, ValueError) as exc:
            # Named, not swallowed: an unreadable note is not counted.
            print(f"[generate-dashboard] {md_path.name}: unreadable ({exc}); "
                  f"not counted as a captured signal", file=sys.stderr)
            return False
        unreadable = []
        for key in ("updated", "created", "date", "ingested"):
            val = fm.get(key)
            if not val:
                continue
            try:
                # A fallback chain (any recent field counts), through the shared coercion.
                if frontmatter_date(val) >= cutoff:
                    return True
            except ValueError:
                unreadable.append(f"{key}={val!r}")
                continue
        if unreadable:
            # Said, not swallowed. A note whose every date field is unreadable is
            # not counted, and the panel prints a number that looks measured.
            print(f"[generate-dashboard] {md_path.name}: no readable date "
                  f"({'; '.join(unreadable)}); not counted as a captured signal",
                  file=sys.stderr)
        return False

    signals = 0
    recent_titles = []
    # A child of the knowledge root another registry name owns (research surveys,
    # intelligence reports, the book library) holds no captured signal; the Odin
    # brain is the one such child this panel counts, by its own name.
    kroot = knowledge_dir()
    brain = odin_brain_dir()
    not_signals = claimed_children(kroot, ignore=("knowledge-base",))
    if brain.is_relative_to(kroot) and brain != kroot:
        not_signals -= {brain.relative_to(kroot).parts[0]}
    for md in kroot.rglob("*.md"):
        if md.name.lower() in ("index.md", "readme.md", "templates.md"):
            continue
        if md.relative_to(kroot).parts[0] in not_signals:
            continue
        if _recent(md):
            signals += 1
            if len(recent_titles) < 5:
                recent_titles.append(md.stem.replace("-", " "))

    promote_ready = last_collect = days_since = None
    # The shared reader checks the helper's exit code, so a crashed helper is
    # reported rather than read as a quiet week.
    cadence, cadence_error = read_cadence_json(
        WORKSPACE, script=ODIN_CADENCE_SCRIPT, timeout=30)
    if cadence_error:
        print(f"[generate-dashboard] odin cadence collect failed: {cadence_error}",
              file=sys.stderr)
    else:
        # Both fields come verbatim from `odin-cadence.py --json`; guarded.
        promote_ready = _as_int_or_count(cadence.get("reflect_clusters"))
        last_collect = cadence.get("last_collect")
        days_since = _as_int_or_count(cadence.get("days_since"))

    return {
        "available": True,
        "signals_week": signals,
        "recent_titles": recent_titles,
        "promote_ready": promote_ready,
        "last_collect": last_collect,
        "days_since": days_since,
        # None when the helper is absent (a legitimate blank), a reason string
        # when it ran and failed: nothing to show versus a broken read.
        "cadence_error": cadence_error,
    }


# ============================================================
# CSS
# ============================================================
#: The engine's own stylesheet for the page, used only when the data folder holds
#: no `dashboard.css`: neutral greys and one blue, system faces, no brand colour
#: and no brand face. It covers the classes the builders below emit, so a fresh
#: install gets a readable page rather than a crash (HOS-483).
DEFAULT_CSS = """
:root{--paper:#f4f4f5;--card:#fff;--ink:#18181b;--ink60:#52525b;--ink35:#a1a1aa;--line:#e4e4e7;
--accent:#2563eb;--orange:#c2410c;--green:#15803d;--red:#b91c1c;
--fh:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;--fm:ui-monospace,Consolas,monospace}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);font:14px/1.45 var(--fh)}
a{color:var(--accent);text-decoration:none}
.wrap{max-width:1280px;margin:0 auto;padding:16px 20px 40px}
.assets{background:#fff7ed;border:1px solid #fdba74;color:#7c2d12;padding:8px 12px;border-radius:6px;margin:0 0 12px}
.tb{display:flex;align-items:center;gap:16px;flex-wrap:wrap;background:var(--card);border:1px solid var(--line);border-radius:8px;padding:8px 14px}
.tb .logo{font-weight:700}
.tb nav{display:flex;flex-wrap:wrap;gap:4px 14px;align-items:center}
.tb nav a{color:var(--ink60)}
.tb nav a.on{color:var(--ink);font-weight:600}
.tb nav i{font-style:normal;color:var(--ink35);margin-left:2px}
.tb nav i.r,.r{color:var(--red)}
.g{color:var(--green)}
.sep{width:1px;height:16px;background:var(--line)}
.hello{display:flex;justify-content:space-between;align-items:baseline;flex-wrap:wrap;margin:18px 2px 12px}
.hello h1{margin:0;font-size:24px;font-weight:600}
.when span{color:var(--ink60);margin-left:8px}
.kpis,.row{display:grid;gap:12px;margin-bottom:12px}
.kpis{grid-template-columns:repeat(auto-fit,minmax(200px,1fr))}
.row{grid-template-columns:repeat(auto-fit,minmax(320px,1fr))}
.k,.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px 14px}
.l,.ph,.key,.dim,.s,.hint,.foot,.more,.quiet{color:var(--ink60)}
.n,.num,.big{font-size:26px;font-weight:600}
.n small{font-size:13px;font-weight:400;color:var(--ink60)}
.mb,.hbar{display:flex;height:6px;background:var(--line);border-radius:3px;overflow:hidden;margin:6px 0}
.mb i,.hbar i{display:block;height:100%}
.bars .bar{display:grid;grid-template-columns:9em 1fr 4em;gap:8px;align-items:center;margin:3px 0}
.bar i{display:block;height:8px;background:var(--accent);border-radius:3px}
.bar em{font-style:normal;text-align:right}
.it{margin:8px 0}
.it .hd{display:flex;gap:8px;align-items:baseline}
.it .hd b{font-size:18px;color:var(--red)}
.it ul{margin:4px 0 0;padding-left:18px}
table{width:100%;border-collapse:collapse}
th,td{text-align:left;padding:5px 6px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--ink60);font-weight:500}
tr.dl{cursor:pointer}
tr.sel td,tr.xp td{background:#eff6ff}
h2,h3{font-size:15px;margin:0 0 8px}
.p{margin-bottom:12px}
.ph b{color:var(--ink);margin-right:8px}
.t span{margin-right:8px;color:var(--ink60)}
"""


def build_css(gt_light_b64="", gt_medium_b64="", missing=None):
    """Brand-compliant CSS for the Morning Dashboard (design 11c).

    Embeds GT Standard fonts as base64 WOFF2 @font-face when provided.
    Falls back to Inter / system stack otherwise.

    Brand authority, both in the data repository: the registry name
    `corporate-style-guide`, and references/brand.css under `skill-brand-assets`
    for `design`

    A data folder with no `dashboard.css` (a fresh install) gets `DEFAULT_CSS`
    and the miss is named in `missing`; before HOS-483 the run ended there.
    A template that exists but does not render (a placeholder mismatch) still
    raises: that is a broken brand file, not an absent one.
    """
    font_face = ""
    if gt_light_b64:
        font_face += f"""
@font-face {{
  font-family: 'GT Standard';
  src: url(data:font/woff2;base64,{gt_light_b64}) format('woff2');
  font-weight: 300;
  font-style: normal;
  font-display: swap;
}}"""
    if gt_medium_b64:
        font_face += f"""
@font-face {{
  font-family: 'GT Standard';
  src: url(data:font/woff2;base64,{gt_medium_b64}) format('woff2');
  font-weight: 500;
  font-style: normal;
  font-display: swap;
}}"""

    try:
        return render_template("dashboard.css", FONT_FACE=font_face)
    except (FileNotFoundError, BrandAssetError) as exc:
        _missing_asset(missing if missing is not None else [], "dashboard stylesheet dashboard.css", exc)
        return font_face + DEFAULT_CSS


# ============================================================
# Shared formatting
# ============================================================
#: How far ahead a deal's next step counts as "due".
DUE_WINDOW_DAYS = 7
#: How many items an action line names under its count.
ACTION_ITEMS = 3
#: Rows of the deal monitor before the rest folds behind "and N more".
MONITOR_ROWS = 5
#: A due date this many days past is a date nobody updated, not a call to make.
STALE_DUE_DAYS = 30
#: What a panel says when its source could not be read. Never a zero.
NOT_AVAILABLE = "not available"

CANONICAL_STAGES = ("Lead", "Qualified", "Demo/POC", "Proposal", "Negotiation", "Won")
_STAGE_COLOURS = {"Lead": "#b9bbff", "Qualified": "#8c8fff", "Demo/POC": "var(--accent)",
                  "Proposal": "#3c40d6", "Negotiation": "var(--orange)", "Won": "var(--green)"}


def _md_plain(text):
    """A pipeline cell as plain text: no emphasis, backticks or link markup.

    Single `*` and `_` are stripped only as a pair around a span that starts and
    ends at a word boundary, so `2*3` and `snake_case` keep their characters.
    """
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", str(text or ""))
    text = re.sub(r"\*\*|__|`", "", text)
    text = re.sub(r"(?<![\w*])\*(?=\S)(.+?)(?<=\S)\*(?![\w*])", r"\1", text)
    text = re.sub(r"(?<![\w_])_(?=\S)(.+?)(?<=\S)_(?![\w_])", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def _due_date(raw):
    """The ISO date a Due Date cell starts with, or None when it has none."""
    match = re.match(r"\s*(\d{4}-\d{2}-\d{2})", str(raw or ""))
    if not match:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


def deals_due(pipeline):
    """Deals whose next step is overdue or due within DUE_WINDOW_DAYS, overdue first.

    Returns (due, undated, later): `due` is [(deal, date)] sorted by date,
    `undated` the deals whose Due Date does not parse, `later` how many are
    due after the window. Every active deal lands in exactly one of the three.
    """
    horizon = _today() + timedelta(days=DUE_WINDOW_DAYS)
    due, undated, later = [], [], 0
    for d in pipeline.get("deals", []):
        when = _due_date(d.get("Due Date", ""))
        if when is None:
            undated.append(d)
        elif when <= horizon:
            due.append((d, when))
        else:
            later += 1
    due.sort(key=lambda pair: pair[1])
    return due, undated, later


def late_deals(pipeline):
    """(overdue [(deal, date)] heaviest first, undated deals heaviest first)."""
    due, undated, _later = deals_due(pipeline)
    overdue = [(d, when) for d, when in due if when < _today()]
    overdue.sort(key=lambda pair: -pair[0].get("_weighted", 0))
    undated = sorted(undated, key=lambda d: -d.get("_weighted", 0))
    return overdue, undated


_NEXT_RE = re.compile(r"\bNEXT:\s*")
# A step ends at its thread reference, at a table cell's end, or at a note the
# log appends after the step's own full stop: a bold `**...` or a bracketed
# `[...` that is not a link. Bold or a link inside the step is the step's own
# markup; `_md_plain` renders it, and a link keeps its text.
_STEP_END_RE = re.compile(
    r"\s+Thread\s+\d{4}-\d{2}-\d{2}|\s\|"
    r"|(?:(?<=[.;!?)])|(?<=[.;!?)]\*\*))\s+(?:\*\*|\[(?![^\]]*\]\())")


def next_step(cell):
    """The step itself: the newest `NEXT:` entry of a Next Action log, not struck through.

    The log runs newest first, so the first `NEXT:` outside a `~~...~~` span is
    the current one. None when the record names no step.
    """
    text = re.sub(r"~~.*?~~", " ", str(cell or ""), flags=re.DOTALL)
    m = _NEXT_RE.search(text)
    if not m:
        return None
    rest = text[m.end():]
    end = _STEP_END_RE.search(rest)
    step = _md_plain(rest[:end.start()] if end else rest)
    return _clip(_sentence_case(step), 200) or None


def _deal_name(deal):
    return _md_plain(deal.get("Company", "")) or "(unnamed deal)"


def _deal_short(deal):
    """The deal's name without its bracketed channel or contact: 'Acme Telecom'."""
    return re.sub(r"\s*\(.*?\)", "", _deal_name(deal)).strip() or _deal_name(deal)


def _money(value):
    return f"${value / 1_000_000:.1f}M" if value >= 100_000 else f"${value:,.0f}"


def _pct(part, whole):
    return f"{(100.0 * part / whole) if whole else 0:.1f}%"


def _bar_width(count, top):
    return f"{max(2, round(100 * count / top)) if count and top else 2}%"


def _clock_of(stamp):
    """HH:MM from a `YYYY-MM-DD HH:MM` stamp, or the stamp itself."""
    m = re.match(r"\s*\d{4}-\d{2}-\d{2}[ T](\d{2}:\d{2})", str(stamp or ""))
    return m.group(1) if m else str(stamp or "")


def _zone_city():
    """'Lisbon' for Europe/Lisbon: the place name of the configured zone, or ''."""
    key = getattr(get_default_tz(), "key", "") or ""
    return key.rsplit("/", 1)[-1].replace("_", " ") if "/" in key else ""


def _quarter_past(heading):
    """('Q3 2026', end date) when the heading names a quarter that has ended, else None."""
    m = re.search(r"\bQ([1-4])\s*(\d{4})\b", heading or "")
    if not m:
        return None
    q, year = int(m.group(1)), int(m.group(2))
    end = date(year + (q == 4), (3 * q) % 12 + 1, 1) - timedelta(days=1)
    return (f"Q{q} {year}", end) if end < _today() else None


def _short_heading(heading):
    """The heading without its 'Qn YYYY' label in front."""
    return re.sub(r"^\s*Q[1-4]\s*\d{4}\s*[—–,:-]*\s*", "", heading or "").strip() or heading


# ============================================================
# Matching deals to the people they are with
# ============================================================
#: Legal-form words dropped from the end of a company name before comparing.
_LEGAL_FORMS = frozenset({
    "llc", "fz", "fze", "fzc", "fzco", "ltd", "limited", "inc", "corp", "corporation", "co",
    "gmbh", "jsc", "pjsc", "ojsc", "cjsc", "plc", "sa", "ag", "bv", "llp", "sarl", "srl",
    "ооо", "оао", "зао", "пао", "ао", "ooo", "mchj", "mmc", "asc", "qsc",
})
#: The legal forms that open a company name in Russian, Uzbek and Azerbaijani use.
_LEADING_LEGAL_FORMS = frozenset({"ооо", "оао", "зао", "пао", "ао", "ooo", "mchj", "mmc", "asc", "qsc"})


def _name_words(text, company=False):
    """A name as a tuple of case-folded words, so names compare word by word.

    Every Unicode letter and digit is kept (NFKC, then casefold): a name written
    in Cyrillic or Chinese keeps its words, never an empty tuple. Bracketed parts, a "Country: " prefix, a " - "
    description and a leading "via" are dropped; dots are removed so "L.L.C" reads
    as "llc"; for a company, legal forms at either end go too.
    """
    text = unicodedata.normalize("NFKC", _md_plain(text)).casefold()
    text = re.sub(r"\(.*?\)", " ", text).replace(".", "")
    text = re.split(r"\s+[—–-]\s+", text.split(": ", 1)[-1])[0]
    words = re.findall(r"[^\W_]+", re.sub(r"^\s*via\s+", "", text))
    while company and words and words[-1] in _LEGAL_FORMS:
        words.pop()
    while company and words and words[0] in _LEADING_LEGAL_FORMS:
        words.pop(0)
    return tuple(words)


def _same_company(a, b):
    """Two company names name the same company: equal word for word, or one is the
    other's leading whole words ("Acme" and "Acme Group"), never a substring
    ("Meta" is not "Metaverse Labs"). A leading match needs four letters or more."""
    wa, wb = _name_words(a, company=True), _name_words(b, company=True)
    if not wa or not wb:
        return False
    short, long_ = sorted((wa, wb), key=len)
    return long_[:len(short)] == short and (wa == wb or len("".join(short)) >= 4)


def _names_person(name, text):
    """The text names the person: their whole name appears as whole words."""
    want, words = _name_words(name), _name_words(text)
    n = len(want)
    return bool(n) and any(words[i:i + n] == want for i in range(len(words) - n + 1))


def _deal_keys(deal):
    name = _md_plain(deal.get("Company", ""))
    base = re.sub(r"\s*\(.*?\)\s*", " ", name).strip()
    inner = [s.strip() for s in re.findall(r"\(([^)]*)\)", name)]
    return base, inner


def _named_in_deal(contact, inner):
    return any(_names_person(contact.get("name"), s) for s in inner)


def deal_contacts(deal, contacts):
    """The contact cards of a deal: same company, or named in the deal's brackets."""
    base, inner = _deal_keys(deal)
    return [c for c in contacts
            if _same_company(c.get("company"), base) or _named_in_deal(c, inner)]


# ============================================================
# Page furniture
# ============================================================
def _tab(href, label, count, red=False, on=False):
    cls = ' class="on"' if on else ""
    tone = ' class="r"' if red else ""
    return f'<a{cls} href="{href}">{esc(label)} <i{tone}>{esc(count)}</i></a>'


def build_topbar(tabs):
    logo = f"{esc(_CO_SHORT)} &middot; Morning" if _CO_SHORT else "Morning"
    first, rest = tabs[:7], tabs[7:]
    return (f'<header class="tb" id="top"><div class="logo">{logo}</div><nav>'
            + "".join(first) + '<span class="sep"></span>' + "".join(rest) + "</nav></header>")


def build_greeting():
    who = get_operator()
    first = "" if who.get("slug") in ("", "operator") else str(who.get("name") or "").split(" ")[0]
    hello = f"Good morning, {esc(first)}" if first else "Good morning"
    city = _zone_city()
    return (f'<div class="hello"><h1>{hello}</h1><div class="when">'
            f'<b>{esc(_now().strftime("%A %Y-%m-%d"))}</b>'
            f'<span>generated {esc(_now().strftime("%H:%M"))}{" " + esc(city) if city else _zone_suffix()}'
            f'</span></div></div>')


# ============================================================
# KPI tiles and the three charts
# ============================================================
def build_kpis(pipeline, promises):
    total = pipeline.get("total_deals", 0)
    stages = pipeline.get("stages", {})
    if not pipeline.get("source_read"):
        na = f'<div class="n dim">?</div><div class="s">pipeline {NOT_AVAILABLE}</div>'
        deals_tile = f'<div class="k"><div class="l">Active deals</div>{na}</div>'
        money_tile = f'<div class="k"><div class="l">Pipeline</div>{na}</div>'
        late_tile = f'<div class="k kr"><div class="l">Next steps late</div>{na}</div>'
    else:
        order = [s for s in CANONICAL_STAGES if stages.get(s)] + sorted(pipeline.get("off_stages", {}))
        segs = "".join(f'<i style="width:{_pct(stages.get(s, 0), total)};'
                       f'background:{_STAGE_COLOURS.get(s, "#d9d7d4")}"></i>' for s in order)
        title = " &middot; ".join(f"{esc(s)} {stages.get(s, 0)}" for s in order)
        deals_tile = (f'<div class="k"><div class="l">Active deals</div><div class="n">{total}</div>'
                      f'<div class="mb" title="{title}">{segs}</div>'
                      f'<div class="s">by stage, lead to negotiation</div></div>')
        value, weighted = pipeline.get("total_value", 0), pipeline.get("weighted_value", 0)
        share = (100.0 * weighted / value) if value else 0
        money_tile = (f'<div class="k"><div class="l">Pipeline</div><div class="n">{_money(value)}</div>'
                      f'<div class="mb"><i style="width:{share:.1f}%;background:var(--green)"></i></div>'
                      f'<div class="s">{share:.0f}% of it weighted</div></div>')
        overdue, undated = late_deals(pipeline)
        late = len(overdue)
        late_tile = (f'<div class="k{" kr" if late else " kg"}"><div class="l">Next steps late</div>'
                     f'<div class="n{" r" if late else " g"}">{late}</div>'
                     f'<div class="mb"><i style="width:{_pct(late, total)};background:var(--red)"></i>'
                     f'<i style="width:{_pct(len(undated), total)};background:#e3a497"></i></div>'
                     f'<div class="s">past their date &middot; {len(undated)} with no date</div></div>')
    if promises.get("failed"):
        promise_tile = (f'<div class="k kr"><div class="l">Promises</div><div class="n dim">?</div>'
                        f'<div class="s">contact cards {NOT_AVAILABLE}</div></div>')
    else:
        owe, owed = len(promises["owe"]), len(promises["owed"])
        dated = "none dated" if not promises.get("dated") else f'{promises["dated"]} dated'
        promise_tile = (f'<div class="k{" kr" if owe else ""}"><div class="l">Promises</div>'
                        f'<div class="n{" r" if owe else ""}">{owe} <small>you owe</small></div>'
                        f'<div class="mb"><i style="width:{_pct(owe, owe + owed)};background:var(--red)"></i>'
                        f'<i style="width:{_pct(owed, owe + owed)};background:var(--accent)"></i></div>'
                        f'<div class="s">{owed} owed to you &middot; {dated}</div></div>')
    return f'<div class="kpis">{deals_tile}{money_tile}{late_tile}{promise_tile}</div>'


def _bars(rows):
    """`rows` is [(label, count_or_text, width, bar class, em class)]."""
    out = []
    for label, shown, width, bar_cls, em_cls in rows:
        bc = f' class="{bar_cls}"' if bar_cls else ""
        ec = f' class="{em_cls}"' if em_cls else ""
        out.append(f'<div class="bar"><span>{esc(label)}</span><i{bc} style="width:{width}"></i>'
                   f'<em{ec}>{esc(shown)}</em></div>')
    return '<div class="bars">' + "".join(out) + "</div>"


def build_charts(pipeline, crm, freshness):
    total = pipeline.get("total_deals", 0)
    if not pipeline.get("source_read"):
        stage_panel = (f'<div class="p"><div class="ph"><b>Deals by stage</b></div>'
                       f'<div class="foot r">The pipeline is {NOT_AVAILABLE}.</div></div>')
        weight_panel = (f'<div class="p"><div class="ph"><b>Weighted pipeline</b></div>'
                        f'<div class="foot r">The pipeline is {NOT_AVAILABLE}.</div></div>')
    else:
        stages = dict(pipeline.get("stages", {}))
        names = list(CANONICAL_STAGES) + sorted(pipeline.get("off_stages", {}))
        top = max([stages.get(s, 0) for s in names] + [1])
        rows = []
        for s in names:
            n = stages.get(s, 0)
            cls = "z" if not n else ("o" if s == "Negotiation" else ("g" if s == "Won" else ""))
            rows.append((s, n, _bar_width(n, top), cls, "" if n else "dim"))
        extra = (f'closed won {pipeline.get("total_won", 0)} &middot; investor talks '
                 f'{pipeline.get("total_investors", 0)} &middot; partnerships '
                 f'{pipeline.get("total_partnerships", 0)}')
        stage_panel = (f'<div class="p"><div class="ph"><b>Deals by stage</b><span>{total} active</span></div>'
                       f'<div class="big"><b>{_money(pipeline.get("total_value", 0))}</b><span>{extra}</span></div>'
                       f'{_bars(rows)}</div>')

        record = next((f for f in freshness if f.get("label") == "pipeline"), {})
        checked = record.get("date")
        stale = record.get("health") == "red"
        checked_txt = (f"data checked {checked}" if checked
                       else _no_date_text(record, "no check date in the record"))
        edited = record.get("edited")
        if edited and checked and edited.isoformat() > checked:
            checked_txt += f", edited {edited.isoformat()}"
        tops = pipeline.get("top_deals", [])
        heaviest = max([w for _d, w in tops] + [1])
        wrows = [(_deal_short(d), _money(w), _bar_width(w, heaviest), "g", "") for d, w in tops]
        tone = ' class="r"' if stale else ""
        weight_panel = (f'<div class="p"><div class="ph"><b>Weighted pipeline</b>'
                        f'<span{tone}>{esc(checked_txt)}</span></div>'
                        f'<div class="big"><b class="gr">{_money(pipeline.get("weighted_value", 0))}</b>'
                        f'<span>top {len(tops)} by weighted value</span></div>{_bars(wrows)}</div>')

    if crm.get("failed"):
        health_panel = (f'<div class="p" id="relationships"><div class="ph"><b>Relationship health</b></div>'
                        f'<div class="foot r">The contact cards are {NOT_AVAILABLE}: '
                        f'{esc(crm["failed"])}</div></div>')
    else:
        counts = [("Overdue", len(crm["red"]), "r"), ("Near", len(crm["yellow"]), "o"),
                  ("OK", len(crm["green"]), "g"), ("Paused", len(crm["gray"]), "z")]
        top = max([n for _l, n, _c in counts] + [1])
        rows = [(label, n, _bar_width(n, top), cls, "") for label, n, cls in counts]
        health_panel = (f'<div class="p" id="relationships"><div class="ph"><b>Relationship health</b>'
                        f'<span>{crm.get("total", 0)} contacts</span></div>'
                        f'<div class="big"><b class="r">{len(crm["red"])} overdue</b><span></span></div>'
                        f'{_bars(rows)}<div class="key"><b>Overdue</b> no touch within the contact\'s '
                        f'rhythm &middot; <b>Near</b> the rhythm runs out soon &middot; <b>OK</b> in rhythm '
                        f'&middot; <b>Paused</b> on hold until a date, or not tracked (team, inactive, '
                        f'closed)</div></div>')
    return f'<div class="row r3">{stage_panel}{weight_panel}{health_panel}</div>'


# ============================================================
# The deal monitor
# ============================================================
def _owed_both_ways(deal, crm, promises):
    """(you owe them, they owe you, the contact names) for one deal, from the cards."""
    people = deal_contacts(deal, crm.get("contacts", []))
    names = {c.get("name") for c in people}
    owe = [p for p in promises["owe"] if p["name"] in names]
    owed = [p for p in promises["owed"] if p["name"] in names]
    return owe, owed, people


def _deal_row(deal, when, crm, promises, open_row):
    step = next_step(deal.get("Next Action", ""))
    step_td = f"<td>{esc(step)}</td>" if step else '<td class="dim">no step recorded</td>'
    if when:
        days = (_today() - when).days
        due_td = f'<td class="m r">{when.isoformat()}, {days}d</td>'
    else:
        due_td = '<td class="m dim">no date</td>'
    owe, owed, people = _owed_both_ways(deal, crm, promises)
    _base, inner = _deal_keys(deal)
    named = [c for c in people if _named_in_deal(c, inner)]
    busy = {p["name"] for p in owe + owed}
    lead = named or [c for c in people if c.get("name") in busy] or people
    who = lead[0].get("name") if lead else ""
    # Both halves speak of the one person the heading names.
    owe = [p for p in owe if p["name"] == who]
    owed = [p for p in owed if p["name"] == who]

    def _half(head, items):
        body = "; ".join(p["text"] for p in items[:2]) if items else "nothing recorded"
        return f'<div><h4>{esc(head)}</h4><p{"" if items else " class=dim"}>{esc(body)}</p></div>'

    if people:
        halves = _half(f"You owe {who}", owe) + _half(f"{who} owes you", owed)
    else:
        halves = ('<div><h4>Contact card</h4><p class="dim">no contact card matches this deal</p></div>'
                  '<div><h4>&nbsp;</h4><p></p></div>')
    sel = " sel" if open_row else ""
    hidden = "" if open_row else " hidden"
    return (f'<tr class="dl{sel}"><td>{esc(_deal_name(deal))}</td>'
            f'<td class="stg">{esc(_md_plain(deal.get("Stage", "")))}</td>'
            f'<td class="m num gr">{_money(deal.get("_weighted", 0))}</td>{step_td}{due_td}</tr>'
            f'<tr class="xp"{hidden}><td class="stg"></td><td colspan="4"><div class="owe">{halves}</div></td></tr>')


def build_deal_monitor(pipeline, crm, promises):
    head = ('<thead><tr><th class="cd">Deal</th><th class="stg">Stage</th>'
            '<th class="num cw">Weighted</th><th>Next step</th>'
            '<th class="cu">Due</th></tr></thead>')
    if not pipeline.get("source_read"):
        return (f'<div class="row" id="pipeline"><div class="p"><div class="ph"><b>Deal monitor</b></div>'
                f'<div class="foot r">The pipeline is {NOT_AVAILABLE}; no deals read.</div></div></div>')
    overdue, undated = late_deals(pipeline)
    late = [(d, w) for d, w in overdue] + [(d, None) for d in undated]
    shown, rest = late[:MONITOR_ROWS], late[MONITOR_ROWS:]
    opened = None
    for i, (d, _w) in enumerate(shown):
        owe, owed, _people = _owed_both_ways(d, crm, promises)
        if owe or owed:
            opened = i
            break
    if opened is None and shown:
        opened = 0
    rows = "".join(_deal_row(d, w, crm, promises, i == opened) for i, (d, w) in enumerate(shown))
    if not late:
        rows = '<tr><td colspan="5" class="dim">No deal has a next step past its date.</td></tr>'
    n_over = sum(1 for _d, w in shown if w)
    hint = (f"{n_over} of {len(overdue)} overdue, {len(undated)} with no date "
            f"&middot; click a row to open what is owed both ways")
    foot = ""
    if rest:
        more_over = len(overdue) - n_over
        more_rows = "".join(_deal_row(d, w, crm, promises, False) for d, w in rest)
        foot = (f'<details class="foot"><summary>and {more_over} more overdue, {len(undated)} with no '
                f'date: open the full list</summary><table>{head}<tbody>{more_rows}</tbody></table>'
                f'</details>')
    return (f'<div class="row" id="pipeline"><div class="p"><div class="ph">'
            f'<b>Deal monitor &middot; next steps by weighted value</b><span>{hint}</span></div>'
            f'<table>{head}<tbody>{rows}</tbody></table>{foot}</div></div>')


# ============================================================
# Today and Unread
# ============================================================
def _duration(raw):
    text = _md_plain(raw)
    return text[:-1] if "h" in text and text.endswith("m") else text


def _sync_hint(source, what):
    """'calendar synced 02:37', with a stale or unknown age said plainly."""
    age = source.get("age_hours")
    stamp = _clock_of(source.get("sync_time")) or "no timestamp"
    if age is None:
        return f"{what} synced {esc(stamp)} (age unknown)"
    if age >= SYNC_STALE_HOURS:
        return f'<span class="r">{what} synced {esc(source.get("sync_time"))}, {age / 24:.0f} days old</span>'
    return f"{what} synced {esc(stamp)}"


def build_today(calendar):
    if not calendar.get("source_read"):
        return (f'<div class="card"><h2>Today</h2><div class="hint r">calendar {NOT_AVAILABLE}: '
                f'not synced</div></div>')
    rows = calendar.get("meetings", [])
    meetings = sum(1 for m in rows if not m.get("_block"))
    blocks = len(rows) - meetings
    city = _zone_city()
    hint = (f'{meetings} meeting{"s" if meetings != 1 else ""} and {blocks} '
            f'block{"s" if blocks != 1 else ""}{", " + esc(city) + " time" if city else ""} '
            f'&middot; {_sync_hint(calendar, "calendar")}')
    body = "".join(
        f'<tr class="{"blk" if m.get("_block") else "mtg"}"><td class="m" style="width:16%">'
        f'{esc(m.get("Time", ""))}</td><td>{esc(_md_plain(m.get("Subject", "")))}</td>'
        f'<td class="m" style="width:14%">{esc(_duration(m.get("Duration", "")))}</td></tr>'
        for m in rows) or '<tr><td colspan="3" class="dim">Nothing on the calendar today.</td></tr>'
    nxt = calendar.get("next_day")
    mon = ""
    if nxt:
        nrows = nxt["rows"]
        n_meet = [m for m in nrows if not m.get("_block")]
        n_blk = len(nrows) - len(n_meet)
        items = "".join(f'<li><b>{esc(m.get("Time", ""))}</b>{esc(_md_plain(m.get("Subject", "")))}</li>'
                        for m in n_meet)
        mon = (f'<div class="mon"><h3>{esc(nxt["date"].strftime("%A %Y-%m-%d"))}: {len(n_meet)} '
               f'meeting{"s" if len(n_meet) != 1 else ""}, {n_blk} block{"s" if n_blk != 1 else ""}'
               f'</h3><ol>{items}</ol></div>')
    return (f'<div class="card" id="today"><h2>Today</h2><div class="hint">{hint}</div>'
            f'<table class="cal"><tbody>{body}</tbody></table>{mon}</div>')


#: Mailbox local parts and domains that send mailings and notifications, not people.
_MAILING_LOCAL_RE = re.compile(
    r"^(?:no-?reply|do-?not-?reply|notifications?|newsletters?|news|info|marketing|hello|team|"
    r"support|mailer|updates?|jobs?|alerts?|digest|billing|receipts?|invoices?|accounts?)\b|noreply",
    re.IGNORECASE)
_MAILING_DOMAIN_RE = re.compile(r"(?:linkedin|mailchimp|sendgrid|hubspot|substack|intuit|expensify)\.",
                                re.IGNORECASE)


def _sender(raw):
    """(display name, is a mailing) for a From cell holding an address."""
    text = _md_plain(raw)
    m = re.search(r"([\w.+-]+)@([\w.-]+)", text)
    if not m:
        return text, False
    local, domain = m.group(1), m.group(2)
    mailing = bool(_MAILING_LOCAL_RE.search(local) or _MAILING_DOMAIN_RE.search(domain))
    if mailing:
        parts = domain.lower().split(".")
        brand = parts[-2] if len(parts) >= 2 else parts[0]
        return brand.capitalize(), True
    named = re.fullmatch(r"([A-Za-z]+)[._]([A-Za-z]+)", local)
    if named:
        return f"{named.group(1).capitalize()} {named.group(2).capitalize()}", False
    return text, False


def _mail_when(stamp):
    m = re.match(r"\s*(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})", str(stamp or ""))
    if not m:
        return _md_plain(stamp)
    try:
        # HOS-566 S14.N1: the mail cache writes the Date text in UTC with no zone marker
        when = datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M").replace(
            tzinfo=timezone.utc).astimezone(get_default_tz())
    except ValueError:
        return _md_plain(stamp)
    hm = when.strftime("%H:%M")
    return hm if when.date() == _today() else f"{when.strftime('%a')} {hm}"


def unread_mail(emails):
    """(people [(name, subject, when)], mailing names) among the unread messages."""
    people, mailings = [], []
    for e in emails.get("emails", []):
        if _md_plain(e.get("Read", "")).lower() != "no":
            continue
        name, mailing = _sender(e.get("From", ""))
        if mailing:
            mailings.append(name)
        else:
            people.append((name, _md_plain(e.get("Subject", "")), _mail_when(e.get("Date", ""))))
    return people, mailings


def build_unread(emails):
    if not emails.get("source_read"):
        return (f'<div class="card"><h2>Unread</h2><div class="hint r">mail {NOT_AVAILABLE}: '
                f'not synced</div></div>')
    people, mailings = unread_mail(emails)
    hint = (f'{len(people)} from people, {len(mailings)} mailing{"s" if len(mailings) != 1 else ""} '
            f'&middot; {_sync_hint(emails, "mail")}')
    body = "".join(f'<tr><td style="width:27%">{esc(n)}</td><td>{esc(s)}</td>'
                   f'<td class="m" style="width:19%">{esc(w)}</td></tr>' for n, s, w in people)
    if not body:
        body = '<tr><td colspan="3" class="dim">Nothing unread from people.</td></tr>'
    more = ""
    if mailings:
        names = ", ".join(dict.fromkeys(mailings))
        more = (f'<div class="more">and {len(mailings)} mailing{"s" if len(mailings) != 1 else ""}: '
                f'{esc(names)}</div>')
    return (f'<div class="card" id="email"><h2>Unread</h2><div class="hint">{hint}</div>'
            f'<table class="cal"><tbody>{body}</tbody></table>{more}</div>')


# ============================================================
# Needs your action
# ============================================================
def _item(count, label, lines, href="", more="", quiet=False, red=True):
    num = esc(str(count))
    num = f'<a href="{href}">{num}</a>' if href else num
    lis = "".join(f"<li>{esc(t)}</li>" for t in lines)
    if more:
        lis += f'<li class="more">{esc(more)}</li>'
    ul = f"<ul>{lis}</ul>" if lis else ""
    cls = "it quiet" if quiet else "it"
    tone = "" if red else ' style="color:var(--ink)"'
    return f'<div class="{cls}"><div class="hd"><b{tone}>{num}</b><span>{esc(label)}</span></div>{ul}</div>'


def _na_item(label):
    return f'<div class="it quiet"><div class="hd"><b>?</b><span>{esc(label)} {NOT_AVAILABLE}</span></div></div>'


def _issue_number(issue):
    m = re.search(r"(\d+)$", str(issue.get("identifier") or ""))
    return int(m.group(1)) if m else 0


def _short_title(title, limit=60):
    """'P1 report loop' from 'P1: report loop: weekly digest for ...'."""
    parts = str(title or "").split(": ")
    short = f"{parts[0]} {parts[1]}" if len(parts) >= 2 and len(parts[0]) <= 4 else str(title or "")
    short = re.split(r"\s(?:from|through|every|for|with|on)\s", short, maxsplit=1)[0]
    return _clip(short, limit)


def _action_title(action):
    title = re.sub(r"^(?:Task|Reply|CRM|Pipeline|Note|Calendar)\s*(?::|->)\s*", "",
                   str(action.get("title") or ""), flags=re.IGNORECASE)
    title = _clip(title.split(";")[0].strip(), 80)
    return f"{title} ({action['priority']})" if action.get("priority") == "P1" else title


def _contact_line(c):
    days = c.get("days_since")
    tail = f", {days} days" if days is not None else ""
    company = f", {c['company']}" if c.get("company") else ""
    return f"{c.get('name', '')}{company}{tail}"


def _is_investor(c):
    return str(c.get("type") or "").lower().startswith("investor")


def overdue_contacts(crm):
    """The overdue contacts, investors first, then the longest overdue."""
    return sorted(crm.get("red", []),
                  key=lambda c: (not _is_investor(c), -(c.get("days_since") or 0)))


def build_action(pipeline, crm, promises, mail_actions, approvals, tracker, freshness,
                 hiring, strategy, cadence, payoff, decisions):
    # Deals
    deals = []
    if pipeline.get("source_read"):
        overdue, _undated = late_deals(pipeline)
        lines = [f"{_deal_short(d)}, {_money(d.get('_weighted', 0))}, {(_today() - w).days} days"
                 for d, w in overdue[:ACTION_ITEMS]]
        more = f"and {len(overdue) - ACTION_ITEMS} more, in the deal monitor" if len(overdue) > ACTION_ITEMS else ""
        deals.append(_item(len(overdue), "next steps overdue", lines, "#pipeline", more))
        old = sum(1 for _d, w in overdue if (_today() - w).days > STALE_DUE_DAYS)
        if old:
            deals.append(_item(old, f"due dates over {STALE_DUE_DAYS} days old",
                               [f"update the dates, not {len(overdue)} calls"], "#pipeline"))
    else:
        deals.append(_na_item("pipeline"))
    if approvals.get("available"):
        cards = approvals["cards"]
        if cards:
            lines = [f"{_md_plain(c.get('title', ''))}, since {str(c.get('created_at') or '')[:10]}"
                     for c in cards[:ACTION_ITEMS]]
            more = f"and {len(cards) - ACTION_ITEMS} more" if len(cards) > ACTION_ITEMS else ""
            deals.append(_item(len(cards), f"card{'s' if len(cards) != 1 else ''} to approve", lines,
                               more=more))
    else:
        deals.append(_na_item("approval queue"))

    # People
    people = []
    if crm.get("failed"):
        people.append(_na_item("contact cards"))
    else:
        red = overdue_contacts(crm)
        more = f"and {len(red) - ACTION_ITEMS} more" if len(red) > ACTION_ITEMS else ""
        people.append(_item(len(red), "contacts past their rhythm",
                            [_contact_line(c) for c in red[:ACTION_ITEMS]], "#relationships", more))
        owe = promises["owe"]
        dated = sorted((p for p in owe if p.get("due")), key=lambda p: p["due"])
        if dated:
            lines = [f"{p['name']}: due {p['due']}" for p in dated[:ACTION_ITEMS]]
        else:
            lines = ["none has a date; see Promises below"] if owe else []
        people.append(_item(len(owe), "promises you owe", lines, "#promises"))

    # Inbox
    inbox = []
    if mail_actions.get("available"):
        prop = mail_actions["proposed"]
        more = (f"and {len(prop) - ACTION_ITEMS} more, from the {mail_actions['date']} review"
                if len(prop) > ACTION_ITEMS else f"from the {mail_actions['date']} review")
        label = "mail actions undecided"
        if mail_actions.get("replies"):
            label += f", {mail_actions['replies']} of them replies"
        inbox.append(_item(len(prop), label, [_action_title(a) for a in prop[:ACTION_ITEMS]], more=more))
    else:
        inbox.append(_na_item("mail review"))
    if tracker.get("available"):
        issues = sorted(tracker["issues"], key=_issue_number)
        more = (f"and {tracker_count(tracker, len(issues) - ACTION_ITEMS)} more"
                if len(issues) > ACTION_ITEMS else "")
        count = tracker_count(tracker)
        inbox.append(_item(count, "tracker issues to triage",
                           [_short_title(i.get("title")) for i in issues[:ACTION_ITEMS]], more=more))
    elif tracker.get("note"):
        inbox.append(f'<div class="it quiet"><div class="hd"><b>-</b><span>{esc(tracker["note"])}'
                     f'</span></div></div>')
    else:
        inbox.append(_na_item("tracker"))

    # Company and records
    company = []
    urgent = hiring.get("urgent", [])
    if urgent:
        company.append(_item(len(urgent), f"urgent hire{'s' if len(urgent) != 1 else ''}",
                             [_md_plain(r.get("Role", "")) for r in urgent[:ACTION_ITEMS]], "#company"))
    stale = sorted((f for f in freshness if f["health"] == "red"),
                   key=lambda f: -(f["age"] if f["age"] is not None else 10 ** 6))
    if stale:
        lines = []
        for f in stale:
            age = f"{f['age']} days" if f["age"] is not None else _no_date_text(f)
            edited = f.get("edited")
            if edited and f.get("date") and edited.isoformat() > f["date"]:
                age += f" (edited {edited.isoformat()})"
            lines.append(f"{f['label']} {age}")
        company.append(_item(len(stale), f"record{'s' if len(stale) != 1 else ''} stale", lines))
    # Gray: the file could not be read, carries no "Last verified" date, or an impossible one.
    unreadable = [f for f in freshness if f["health"] == "gray"]
    if unreadable:
        lines = [f"{f['label']}, " + (f"impossible date {f['date']}" if f.get("date")
                                      else "no readable check date") for f in unreadable]
        company.append(_item(len(unreadable), "unreadable or unmarked", lines))
    past = _quarter_past(strategy.get("heading", ""))
    if past:
        company.append(_item(past[0].split()[0], "heading names a past quarter", [], "#company", quiet=True))
    if cadence.get("newsletter_status") == "BEHIND":
        company.append(_item(cadence["newsletter_days"], "days since the newsletter", [], quiet=True))
    if payoff.get("available") and (payoff.get("promote_ready") or 0) > 0:
        n = payoff["promote_ready"]
        company.append(_item(n, f"note cluster{'s' if n != 1 else ''} ready to become a principle",
                             ["run /odin reflect"]))
    elif payoff.get("cadence_error"):
        company.append(_na_item("note clusters"))
    found = decisions.get("decisions", [])
    if found:
        company.append(_item(len(found), f"decision{'s' if len(found) != 1 else ''} logged in "
                             f"{DECISION_WINDOW_DAYS} days",
                             [f"{d['date']} {d['thread']}: {_clip(d['text'], 80)}" for d in found[:ACTION_ITEMS]],
                             red=False))
    if not company:
        company.append('<div class="it quiet"><div class="hd"><span>nothing waiting</span></div></div>')

    if decisions.get("failed") or (decisions.get("skipped") and not decisions.get("threads_read")):
        quiet = "the business threads could not be read"
    elif not decisions.get("threads_read"):
        quiet = "no business threads recorded"
    elif found:
        quiet = f"{len(found)} decision{'s' if len(found) != 1 else ''} logged in {DECISION_WINDOW_DAYS} days"
    else:
        quiet = f"no decisions logged in the business threads in {DECISION_WINDOW_DAYS} days"
    groups = (f'<div class="grp" id="action-deals"><h4>Deals</h4>{"".join(deals)}</div>'
              f'<div class="grp" id="action-people"><h4>People</h4>{"".join(people)}</div>'
              f'<div class="grp" id="action-inbox"><h4>Inbox</h4>{"".join(inbox)}</div>'
              f'<div class="grp" id="action-records"><h4>Company and records</h4>{"".join(company)}</div>')
    return (f'<div class="row"><div class="p act"><div class="ph"><b>Needs your action</b>'
            f'<span>by area &middot; click a count to drill in &middot; {esc(quiet)}</span></div>'
            f'<div class="groups">{groups}</div></div></div>')


# ============================================================
# Promises, and the company strip
# ============================================================
def _promise_rank(promises, crm, pipeline):
    """Order: people on the heaviest late deal first, then investors, then longest overdue."""
    weight = {}
    overdue, _undated = late_deals(pipeline)
    for d, _when in overdue:
        for c in deal_contacts(d, crm.get("contacts", [])):
            weight[c.get("name")] = max(weight.get(c.get("name"), 0), d.get("_weighted", 0))

    def key(p):
        return (-weight.get(p["name"], 0), not _is_investor(p), -(p.get("days_since") or 0))
    return key


def build_promises(promises, crm, pipeline):
    if promises.get("failed"):
        na = f'<div class="foot r">The contact cards are {NOT_AVAILABLE}.</div>'
        return (f'<div class="row rh" id="promises"><div class="p"><div class="ph"><b>Promises you owe</b>'
                f'</div>{na}</div><div class="p"><div class="ph"><b>Promised to you</b></div>{na}</div></div>')
    key = _promise_rank(promises, crm, pipeline)
    overdue, undated = late_deals(pipeline)
    first = (overdue + [(d, None) for d in undated])[:1]
    linked = ({c.get("name") for c in deal_contacts(first[0][0], crm.get("contacts", []))}
              if first else set())

    def panel(title, items, tone, foot_extra=""):
        items = sorted(items, key=key)
        dated = sum(1 for p in items if p.get("due"))
        hint = "no due dates recorded" if not dated else f"{dated} with a due date"
        rows = "".join(
            f'<tr{" class=sel" if p["name"] in linked else ""}><td style="width:30%">{esc(p["name"])}'
            f'{"<br><span class=dim>" + esc(p["company"]) + "</span>" if p.get("company") else ""}</td>'
            f'<td>{esc(p["text"])}{" <span class=r>due " + esc(p["due"]) + "</span>" if p.get("due") else ""}'
            f'</td></tr>' for p in items[:ACTION_ITEMS])
        if not rows:
            rows = '<tr><td class="dim">none recorded</td></tr>'
        more = [f"and {len(items) - ACTION_ITEMS} more"] if len(items) > ACTION_ITEMS else []
        if foot_extra:
            more.append(foot_extra)
        foot = f'<div class="foot">{esc(" · ".join(more))}</div>' if more else ""
        return (f'<div class="p"><div class="ph"><b>{title} &middot; <span class="{tone}">{len(items)}</span></b>'
                f'<span>{hint}</span></div><table><tbody>{rows}</tbody></table>{foot}</div>')

    unclear = promises.get("unclear", 0)
    extra = (f"{unclear} more open notes in contact cards do not say who owes whom." if unclear else "")
    return (f'<div class="row rh" id="promises">{panel("Promises you owe", promises["owe"], "r")}'
            f'{panel("Promised to you", promises["owed"], "ac", extra)}</div>')


def build_strip(hiring, strategy, cadence, freshness):
    total = hiring.get("total", 0)
    urgent = hiring.get("urgent", [])
    record = next((f for f in freshness if f.get("label") == "hiring"), {})
    checked = (f'list checked {record["date"]}' if record.get("date")
               else _no_date_text(record, "no check date in the list"))
    p1, p2, p3 = len(hiring.get("p1", [])), len(hiring.get("p2", [])), len(hiring.get("p3", []))
    if hiring.get("available") and not total:
        hire = (f'<div class="t"><span>Hiring</span><b>0 open</b>'
                f'<div class="s">{esc(checked)}</div></div>')
    elif total:
        u = (f' <small>&middot; {len(urgent)} urgent: '
             f'{esc(", ".join(_md_plain(r.get("Role", "")) for r in urgent))}</small>') if urgent else ""
        hire = (f'<div class="t"><span>Hiring</span><b>{total} open{u}</b><div class="hbar">'
                f'<i style="width:{_pct(p1, total)};background:var(--red)"></i>'
                f'<i style="width:{_pct(p2, total)};background:var(--orange)"></i>'
                f'<i style="width:{_pct(p3, total)};background:var(--accent)"></i></div>'
                f'<div class="s{" r" if record.get("health") == "red" else ""}">P1 {p1} &middot; P2 {p2} '
                f'&middot; P3 {p3} &middot; {esc(checked)}</div></div>')
    else:
        hire = f'<div class="t"><span>Hiring</span><b class="dim">{NOT_AVAILABLE}</b></div>'

    heading = strategy.get("heading", "")
    indicators = strategy.get("indicators") or []
    n_ind = f'{len(indicators)} stated indicator{"s" if len(indicators) != 1 else ""}'
    if heading:
        past = _quarter_past(heading)
        label = re.search(r"\bQ[1-4]\s*\d{4}\b", heading)
        if past:
            sub = f'<div class="s r">labelled {past[0]}, which ended {past[1].isoformat()} &middot; {n_ind}</div>'
        else:
            sub = f'<div class="s">{"labelled " + label.group(0) + " &middot; " if label else ""}{n_ind}</div>'
        tip = esc(" | ".join(indicators))
        head = (f'<div class="t" title="{tip}"><span>Heading</span><b>{esc(_short_heading(heading))}</b>'
                f'{sub}</div>')
    else:
        head = f'<div class="t"><span>Heading</span><b class="dim">not set</b></div>'

    if cadence.get("linkedin_status") == "NO DATA":
        li = f'<div class="t"><span>LinkedIn this week</span><b class="dim">{NOT_AVAILABLE}</b></div>'
    else:
        n = cadence.get("linkedin_count_week", 0)
        ok = n >= LINKEDIN_TARGET
        li = (f'<div class="t"><span>LinkedIn this week</span><b class="{"gr" if ok else "r"}">{n} of '
              f'{LINKEDIN_TARGET} <small>published</small></b><div class="hbar"><i style="width:'
              f'{min(100, round(100 * n / LINKEDIN_TARGET))}%;background:var(--{"green" if ok else "red"})">'
              f'</i></div><div class="s">target {LINKEDIN_TARGET} a week</div></div>')
    return f'<div class="ticks" id="company">{hire}{head}{li}</div>'


_TOGGLE_JS = ("document.addEventListener('click',function(e){var r=e.target.closest('tr.dl');"
              "if(!r)return;var x=r.nextElementSibling;if(!x||!x.classList.contains('xp'))return;"
              "x.hidden=!x.hidden;r.classList.toggle('sel',!x.hidden);});")


# ============================================================
# CLI / Main
# ============================================================
def generate_html(crm, pipeline, calendar, emails, strategy, freshness, hiring, content_cadence,
                  capture_payoff=None, decisions=None, promises=None, mail_actions=None,
                  approvals=None, tracker=None):
    missing = []
    gt_light_b64 = brand_font_b64("font_gt_l_light", missing)
    gt_medium_b64 = brand_font_b64("font_gt_l_medium", missing)
    css = build_css(gt_light_b64, gt_medium_b64, missing)
    decisions = decisions or {}
    promises = promises or collect_promises(crm)
    mail_actions = mail_actions or {}
    approvals = approvals or {}
    tracker = tracker or {}

    overdue, _undated = late_deals(pipeline)
    stale = sum(1 for f in freshness if f["health"] == "red")
    unreadable = sum(1 for f in freshness if f["health"] == "gray")
    # "current" only when every record is green or yellow.
    fresh_txt = ", ".join(p for p in (f"{stale} stale" if stale else "",
                                      f"{unreadable} unreadable" if unreadable else "") if p) or "current"
    past = _quarter_past(strategy.get("heading", ""))
    quarter = re.search(r"\bQ[1-4]\b", strategy.get("heading", ""))
    li_n = content_cadence.get("linkedin_count_week", 0)
    li_known = content_cadence.get("linkedin_status") != "NO DATA"
    tabs = [
        _tab("#top", "Overview", _today().strftime("%d %b").lstrip("0"), on=True),
        _tab("#pipeline", "Pipeline", f"{len(overdue)} late" if pipeline.get("source_read") else "?",
             red=bool(overdue)),
        _tab("#relationships", "Relationships", len(crm.get("red", [])) if not crm.get("failed") else "?",
             red=bool(crm.get("red"))),
        _tab("#promises", "Promises", len(promises["owe"]) if not promises.get("failed") else "?",
             red=bool(promises["owe"])),
        _tab("#company", "Hiring", f"{hiring.get('total', 0)} open" if hiring.get("available") else "?"),
        _tab("#company", "Content", f"{li_n} of {LINKEDIN_TARGET}" if li_known else "?",
             red=li_known and li_n < LINKEDIN_TARGET),
        _tab("#action-inbox", "Tracker", tracker_count(tracker) if tracker.get("available") else "?"),
        _tab("#company", "Heading check", quarter.group(0) if quarter else "-", red=bool(past)),
        _tab("#action-records", "Data freshness", fresh_txt, red=bool(stale or unreadable)),
    ]

    sections = [
        (f'<div class="assets">Brand assets missing: {esc(", ".join(missing))}. This page is drawn '
         f'without them (a missing stylesheet means the engine&#39;s default styling); '
         f'nothing was substituted for them.</div>'
         if missing else ""),
        build_topbar(tabs),
        build_greeting(),
        build_kpis(pipeline, promises),
        build_charts(pipeline, crm, freshness),
        build_deal_monitor(pipeline, crm, promises),
        f'<div class="row r2">{build_today(calendar)}{build_unread(emails)}</div>',
        build_action(pipeline, crm, promises, mail_actions, approvals, tracker, freshness,
                     hiring, strategy, content_cadence, capture_payoff or {}, decisions),
        build_promises(promises, crm, pipeline),
        build_strip(hiring, strategy, content_cadence, freshness),
    ]

    # Inter fallback (Google Fonts) only loaded if GT Standard embed failed.
    inter_link = ""
    if not gt_light_b64 or not gt_medium_b64:
        inter_link = (
            '<link rel="preconnect" href="https://fonts.googleapis.com"/>\n'
            '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin/>\n'
            '<link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;700&display=swap" rel="stylesheet"/>'
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Morning Dashboard &middot; {esc(_today().strftime("%Y-%m-%d"))}</title>
{inter_link}
<style>{css}</style>
</head>
<body>
<div class="wrap">
{"".join(sections)}
</div>
<script>{_TOGGLE_JS}</script>
</body>
</html>"""


def main():
    parser = argparse.ArgumentParser(description="CEO Morning Dashboard Generator")
    parser.add_argument("--output-dir", help="Custom output directory")
    parser.add_argument("--pdf", action="store_true", help="Also generate PDF via html-to-pdf.py")
    args = parser.parse_args()

    # Determine output directory
    out_dir = (Path(args.output_dir) if args.output_dir
               else dashboard_dir() / _today().strftime("%Y-%m-%d"))
    out_dir.mkdir(parents=True, exist_ok=True)

    html_path = out_dir / "morning-dashboard.html"

    print("Collecting data...")

    crm = collect_crm_health()
    # Four buckets, four numbers.
    print(f"  CRM: {crm['total']} contacts ({len(crm['red'])} red, {len(crm['yellow'])} yellow, "
          f"{len(crm['green'])} green, {len(crm['gray'])} paused)")

    pipeline = collect_pipeline()
    print(f"  Pipeline: {pipeline['total_deals']} deals, {pipeline['total_investors']} investors, {pipeline['total_partnerships']} partnerships")

    decisions = collect_decisions()
    print(f"  Deals/decisions/commitments: {len(pipeline['deals'])} deal rows, "
          f"{len(decisions['decisions'])} decisions in {DECISION_WINDOW_DAYS}d "
          f"({decisions['threads_read']} threads read, {decisions['skipped']} skipped), "
          f"{len(crm['commitments_due'])} commitments due")

    calendar = collect_calendar()
    blocks = sum(1 for m in calendar["meetings"] if m.get("_block"))
    # "meetings today" counts meetings only; the operator's own blocks are named apart.
    print(f"  Calendar: {len(calendar['meetings']) - blocks} meetings today, {blocks} blocks")

    emails = collect_emails()
    people, mailings = unread_mail(emails)
    print(f"  Email: {emails['count']} recent emails, {len(people)} unread from people, "
          f"{len(mailings)} unread mailings")

    strategy = collect_strategy()
    print(f"  Strategy: heading = {strategy['heading']}")

    freshness = collect_freshness()
    print(f"  Freshness: {freshness_summary(freshness)}")

    hiring = collect_hiring()
    print(f"  Hiring: {hiring['total']} open roles ({len(hiring['p1'])} P1, {len(hiring['p2'])} P2, {len(hiring['p3'])} P3), {len(hiring['urgent'])} urgent")

    content_cadence = collect_content_cadence()
    print(f"  Content: newsletter {content_cadence['newsletter_status']}, LinkedIn {content_cadence['linkedin_status']} ({content_cadence['linkedin_count_week']} published this week)")

    promises = collect_promises(crm)
    print(f"  Promises: {len(promises['owe'])} you owe, {len(promises['owed'])} owed to you, "
          f"{promises['unclear']} that do not say")

    mail_actions = collect_mail_actions()
    print("  Mail review: " + (f"{len(mail_actions['proposed'])} undecided from {mail_actions['date']}"
                               if mail_actions["available"] else NOT_AVAILABLE))

    approvals = collect_approvals()
    print("  Approval queue: " + (f"{len(approvals['cards'])} pending" if approvals["available"]
                                  else NOT_AVAILABLE))

    tracker = collect_tracker()
    print("  " + (f"Tracker: {tracker_count(tracker)} at backlog" if tracker["available"]
                  else tracker.get("note") or f"Tracker: {NOT_AVAILABLE}"))

    capture_payoff = collect_capture_payoff()
    if capture_payoff.get("available"):
        promote_ready = capture_payoff.get("promote_ready")
        clusters = "unknown" if promote_ready is None else promote_ready
        line = (f"  Capture payoff: {capture_payoff['signals_week']} signals/7d, "
                f"{clusters} cluster(s) to promote")
        if capture_payoff.get("cadence_error"):
            line += f" [cadence unread: {capture_payoff['cadence_error']}]"
        print(line)

    print("\nGenerating HTML...")
    html_content = generate_html(crm, pipeline, calendar, emails, strategy, freshness, hiring,
                                 content_cadence, capture_payoff, decisions, promises,
                                 mail_actions, approvals, tracker)
    html_path.write_text(html_content, encoding="utf-8")
    size = html_path.stat().st_size
    print(f"  Dashboard: {html_path}")
    print(f"  Size: {size:,} bytes")

    pdf_failed = False
    if args.pdf:
        print("\nGenerating PDF...")
        pdf_path = out_dir / "morning-dashboard.pdf"
        try:
            subprocess.run(
                [str(venv_python()), str(HTML_TO_PDF_SCRIPT), str(html_path), str(pdf_path)],
                check=True, timeout=60
            )
        except Exception as e:
            print(f"  PDF generation failed: {e}", file=sys.stderr)
            pdf_failed = True

    # A requested output that was not produced is a failed run.
    if pdf_failed:
        print("\nDone, WITHOUT the requested PDF.")
        return 1

    print("\nDone.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
