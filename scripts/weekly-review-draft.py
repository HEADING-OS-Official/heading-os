#!/usr/bin/env python3
"""Weekly review draft, ready every Friday at 18:00 in HEADING_OS_TZ (HOS-443).

Builds a DRAFT of the CEO weekly review from records, read only, and one call to
the LOCAL model through the inference queue (`scripts/utils/inference_queue.py`,
Lemonade only). The draft is saved under the registry name `drafts`, in a new
folder `YYYY-MM-DD-HHMM_weekly-review-draft` named for the run time (then `-2`,
`-3` when that folder exists), as
`weekly-review-DRAFT.md`. Never under `weekly-reviews`: `weekly_review_state` in
`scripts/utils/ops_signals.py` counts any file there as a finished review.

Usage:
    weekly-review-draft.py run
    weekly-review-draft.py run --dry-run    # print each input's count; no model, no write

The week is Monday 00:00 to the run time, in HEADING_OS_TZ. Inputs, all read only:
    commitments  the register (`connect_readonly()` of scripts/commitments.py);
                 due this week by column `due`, done this week by column `updated`
    pipeline     the "## Pipeline Summary" table of the record `pipeline`, compared
                 with the same table in the newest earlier draft under `drafts`
    threads      `scripts/thread.py list --type business --status active`
    meetings     the day files of `exchange-calendar-cache` for the week's dates
    to confirm   the open review rows of the register worth confirming, by
                 `live_review()` of scripts/commitments.py, the selection of
                 `commitments.py review --live` (HOS-471); no model call for it
Dashboard figures are not read.

The draft carries a section "Commitments to confirm" with those rows. After a
draft is written (never in --dry-run), one plain-text line goes to the
operator's own bot through `telegram_notify.notify`: "Weekly review draft
ready: N commitments to confirm. <draft path>". The recipient is read as
`scripts/dashboard-telegram-notify.py` reads it (OPS_RADAR_TELEGRAM_TARGET,
then ODIN_CADENCE_TELEGRAM_TARGET); a missing recipient or a failed send is
said on stderr and never fails the run.

Nothing else sends, posts or fetches. The other call out of the process is the
local inference queue, which refuses any provider but Lemonade (`QueueRefused`).

Exit codes: 0 a draft was written (missing inputs are placeholder lines, a model
that did not answer is a fallback line); 1 the draft cannot be written, or the
queue raised QueueRefused or InferenceHostUnavailable (then nothing is written).
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.utils.data_path import data_path, data_write_dir  # noqa: E402
from scripts.utils.paths import load_env  # noqa: E402
from scripts.utils.workspace import get_default_tz  # noqa: E402

# ============================================================
# Configuration
# ============================================================

PROMPT_FILE = ROOT / "scripts" / "prompts" / "weekly-review-draft.txt"
FOLDER_SUFFIX = "_weekly-review-draft"
DRAFT_FILE = "weekly-review-DRAFT.md"
QUEUE_TIMEOUT_S = 600
RUN_DEADLINE = timedelta(hours=6)
MAX_TOKENS = 2048
INPUT_CAP = 4000
SIEVE_DAYS = 14
THREAD_TIMEOUT_S = 120

H_PIPELINE = "## Pipeline Movement"
H_PRIORITIES = "## This Week's Top 3 Priorities"

# Headings in order, each with the input it needs when it is not drafted here.
SECTIONS = [
    ("## Previous Week Continuity", "the previous finished review under weekly-reviews"),
    ("## Sea State", "the operator's read of external conditions this week"),
    ("## Heading Confirmation", "the operator's confirmation of the current heading"),
    (H_PIPELINE, None),
    ("## Commitments", None),
    ("## Commitments to confirm", None),
    ("## Meetings Held", None),
    ("## Active Threads", None),
    ("## Team State", "the operator's read of the team this week"),
    ("## Content Pulse", "the content calendar and this week's published posts"),
    (H_PRIORITIES, None),
    ("## Course Corrections", "the operator's review of drift this week"),
    ("## Suggested Skills This Week", "the skill catalog matched to this week's priorities"),
    ("## Context Refresh Prompt", "the stale-file list of the data freshness check"),
    ("## Knowledge Capture", "the operator's notes and decisions of the week"),
]

# ============================================================
# The week
# ============================================================


def week_bounds(now: datetime) -> tuple[datetime, datetime]:
    """Monday 00:00 of the run's week, in the run's timezone, and the run time."""
    monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return monday, now


def _cap(text: str) -> str:
    return text if len(text) <= INPUT_CAP else text[:INPUT_CAP] + "\n(cut)"


# ============================================================
# Inputs
# ============================================================


def read_commitments(start: datetime, now: datetime, tz) -> dict:
    """Due and done this week, and open ones due in the 7 days after the run date, from the register."""
    from scripts.commitments import connect_readonly

    out = {"register": False, "due": [], "done": [], "next7": [], "newest": None, "missing": None}
    try:
        conn = connect_readonly()
        if conn is None:
            out["missing"] = "(no register yet)"
            return out
        try:
            rows = conn.execute("SELECT * FROM entries ORDER BY due IS NULL, due, id").fetchall()
        finally:
            conn.close()
    except Exception as exc:  # DataPathError and its kin, sqlite3.Error: the register cannot be read
        print(f"weekly-review-draft: commitments register not readable ({exc})", file=sys.stderr)
        out["missing"] = "(commitments register not readable)"
        return out
    out["register"] = True
    today = now.date()
    for r in rows:
        line = f"{r['due'] or '-'} {r['owner']} -> {r['counterparty']}: {r['what']}"
        due = _as_date(r["due"])
        if r["status"] == "open" and due is not None:
            if start.date() <= due <= today:
                out["due"].append(line)
                out["newest"] = max(filter(None, [out["newest"], due]))
            if today < due <= today + timedelta(days=7):
                out["next7"].append(line)
        if r["status"] == "done":
            updated = _as_local(r["updated"], tz)
            if updated is not None and start <= updated <= now:
                out["done"].append(line)
                out["newest"] = max(filter(None, [out["newest"], updated.date()]))
    return out


def read_to_confirm() -> dict:
    """HOS-471: the open review rows worth confirming, by `live_review()` of the register."""
    from scripts.commitments import connect_readonly, live_review, live_review_line

    out = {"items": [], "missing": None}
    try:
        conn = connect_readonly()
        if conn is None:
            out["missing"] = "(no register yet)"
            return out
        try:
            out["items"] = [live_review_line(i) for i in live_review(conn)]
        finally:
            conn.close()
    except Exception as exc:  # DataPathError and its kin, sqlite3.Error, a malformed candidate: not readable
        print(f"weekly-review-draft: review queue not readable ({exc})", file=sys.stderr)
        out["missing"] = "(review queue not readable)"
    return out


def _as_date(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def _as_local(value, tz) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=tz)).astimezone(tz)


def parse_table(text: str, heading: str) -> tuple[list[str], dict[str, list[str]]] | None:
    """The first markdown table under `heading` (until the next `## `), or None.

    Returns (raw table lines, rows keyed by their first cell, header excluded).
    """
    lines = text.splitlines()
    try:
        i = next(n for n, ln in enumerate(lines) if ln.strip() == heading)
    except StopIteration:
        return None
    raw: list[str] = []
    for ln in lines[i + 1:]:
        if ln.startswith("## "):
            break
        if ln.strip().startswith("|"):
            raw.append(ln.rstrip())
        elif raw:
            break
    if not raw:
        return None
    rows: dict[str, list[str]] = {}
    for ln in raw[1:]:
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        if all(re.fullmatch(r":?-+:?", c) for c in cells if c):
            continue
        rows[cells[0]] = cells[1:]
    return raw, rows


FOLDER_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}-\d{4})" + re.escape(FOLDER_SUFFIX) + r"(?:-(\d+))?$")


def folder_key(name: str) -> tuple[str, int] | None:
    """(run time, suffix) of a draft folder name, the suffix 1 when absent; None for any other name."""
    m = FOLDER_RE.match(name)
    return (m.group(1), int(m.group(2) or 1)) if m else None


def free_folder(drafts: Path | None, stamp: str) -> str:
    """`<stamp>_weekly-review-draft`, or the first free `-2`, `-3` ... when it exists."""
    base = stamp + FOLDER_SUFFIX
    if drafts is None:
        return base
    name, n = base, 1
    while (drafts / name).exists():
        n += 1
        name = f"{base}-{n}"
    return name


def earlier_draft(drafts: Path | None, own_folder: str) -> Path | None:
    """The draft file of the newest earlier draft folder, by run time and suffix."""
    if drafts is None or not drafts.is_dir():
        return None
    own = folder_key(own_folder)
    folders = sorted((p for p in drafts.glob(f"*{FOLDER_SUFFIX}*")
                      if p.is_dir() and folder_key(p.name) is not None and folder_key(p.name) < own),
                     key=lambda p: folder_key(p.name), reverse=True)
    for p in folders:
        if (p / DRAFT_FILE).is_file():
            return p / DRAFT_FILE
    return None


def read_pipeline(drafts: Path | None, own_folder: str) -> dict:
    out = {"table": None, "rows": 0, "moves": [], "compared": None, "missing": None}
    try:
        text = data_path("pipeline").read_text(encoding="utf-8")
    except Exception as exc:  # DataPathError and its kin, OSError, UnicodeDecodeError
        print(f"weekly-review-draft: pipeline record not readable: {exc}", file=sys.stderr)
        out["missing"] = "(pipeline record not readable)"
        return out
    now_table = parse_table(text, "## Pipeline Summary")
    if now_table is None:
        out["missing"] = "(pipeline record has no Pipeline Summary table)"
        return out
    raw, rows = now_table
    out["table"], out["rows"] = "\n".join(raw), len(rows)
    prev_file = earlier_draft(drafts, own_folder)
    if prev_file is None:
        out["moves"] = ["moves: no earlier draft to compare"]
        return out
    out["compared"] = prev_file.parent.name
    try:
        prev = parse_table(prev_file.read_text(encoding="utf-8"), H_PIPELINE)
    except (OSError, UnicodeDecodeError) as exc:  # a path already resolved: only the read can fail
        print(f"weekly-review-draft: earlier draft not readable: {exc}", file=sys.stderr)
        prev = None
    if prev is None:
        out["moves"] = [f"moves: the earlier draft {prev_file.parent.name} has no pipeline table to compare"]
        return out
    old = prev[1]
    for key, cells in rows.items():
        if key not in old:
            out["moves"].append(f"new: {key}: {' | '.join(cells)}")
        elif old[key] != cells:
            out["moves"].append(f"changed: {key}: {' | '.join(old[key])} -> {' | '.join(cells)}")
    for key, cells in old.items():
        if key not in rows:
            out["moves"].append(f"gone: {key}: {' | '.join(cells)}")
    if not out["moves"]:
        out["moves"] = [f"moves: none since the draft {prev_file.parent.name}"]
    return out


def read_threads() -> dict:
    cmd = [str(ROOT / ".venv" / "bin" / "python"), str(ROOT / "scripts" / "thread.py"),
           "list", "--type", "business", "--status", "active"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=THREAD_TIMEOUT_S, cwd=ROOT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"weekly-review-draft: thread list failed: {exc}", file=sys.stderr)
        return {"items": [], "failed": f"(thread list failed: {type(exc).__name__})"}
    if res.returncode != 0:
        print(f"weekly-review-draft: thread list exit {res.returncode}: {res.stderr.strip()}", file=sys.stderr)
        return {"items": [], "failed": f"(thread list failed: exit {res.returncode})"}
    return {"items": [ln.strip() for ln in res.stdout.splitlines() if ln.strip().startswith("[")],
            "failed": None}


def read_meetings(start: datetime, now: datetime) -> dict:
    """Meetings held from Monday to the run time, by the row test of `_calendar_index`."""
    out = {"items": [], "missing": None, "newest": None}
    try:
        cal = data_path("exchange-calendar-cache")
    except Exception as exc:  # DataPathError and its kin: the cache cannot be named
        print(f"weekly-review-draft: calendar cache not readable ({exc})", file=sys.stderr)
        out["missing"] = "(no calendar cache)"
        return out
    if not cal.is_dir():
        out["missing"] = "(no calendar cache)"
        return out
    day = start.date()
    while day <= now.date():
        f = cal / f"{day.isoformat()}.md"
        if f.is_file():
            try:
                text = f.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                print(f"weekly-review-draft: calendar {f.name} skipped: {exc}", file=sys.stderr)
                text = ""
            for ln in text.splitlines():
                cells = [c.strip() for c in ln.strip().strip("|").split("|")]
                if len(cells) >= 2 and re.fullmatch(r"\d{1,2}:\d{2}", cells[0]):
                    hh, mm = (int(x) for x in cells[0].split(":"))
                    if day == now.date() and (hh, mm) > (now.hour, now.minute):
                        continue  # later today: not held yet
                    out["items"].append(f"{day.isoformat()} {hh:02d}:{mm:02d} {cells[1]}")
                    out["newest"] = day
        day += timedelta(days=1)
    return out


def sieve_line() -> str:
    try:
        log = data_path("commitments") / "sieve" / "log"
        n = len(list(log.glob("*.jsonl"))) if log.is_dir() else 0
    except Exception as exc:  # DataPathError and its kin: counted as none, said on stderr
        print(f"weekly-review-draft: sieve log not readable ({exc})", file=sys.stderr)
        n = 0
    if n >= SIEVE_DAYS:
        return f"Sieve (shadow): {n} days logged"
    return f"Sieve (shadow): {n} of {SIEVE_DAYS} days logged, numbers from {SIEVE_DAYS}"


# ============================================================
# Drafting
# ============================================================


def commitments_text(c: dict) -> str:
    if not c["register"]:
        return c["missing"]
    due = "\n".join(f"- {x}" for x in c["due"]) or "- none"
    done = "\n".join(f"- {x}" for x in c["done"]) or "- none"
    return f"Due this week:\n{due}\n\nDone this week:\n{done}"


def fill_prompt(template: str, week: str, inputs: dict[str, str]) -> str:
    out = template.replace("{week}", week)
    for key in ("pipeline", "moves", "commitments", "meetings", "threads"):
        out = out.replace("{" + key + "}", _cap(inputs[key]))
    return out


def split_answer(content: str | None) -> tuple[str, str] | None:
    """The text under the two drafted headings, or None when off contract."""
    if not content:
        return None
    lines = content.strip().splitlines()
    idx = {h: next((n for n, ln in enumerate(lines) if ln.strip() == h), None) for h in (H_PIPELINE, H_PRIORITIES)}
    if None in idx.values():
        return None

    def body(h: str) -> str:
        start = idx[h] + 1
        end = next((n for n in range(start, len(lines)) if lines[n].startswith("#")), len(lines))
        return "\n".join(lines[start:end]).strip()

    a, b = body(H_PIPELINE), body(H_PRIORITIES)
    return (a, b) if a and b else None


def ask_model(prompt: str, tz, now: datetime, model: str) -> tuple[tuple[str, str] | None, str | None]:
    """One queue call. Returns (sections, fallback note). Raises QueueRefused and kin."""
    from scripts.commitments import _body, _content
    from scripts.utils import inference_queue

    deadline = (now + RUN_DEADLINE).astimezone(tz).isoformat(timespec="seconds")
    answer = inference_queue.submit_and_wait(model, _body(prompt, MAX_TOKENS, None), deadline, QUEUE_TIMEOUT_S)
    if answer is None:
        return None, "(model did not answer: drafted sections left as input lists)"
    sections = split_answer(_content(answer))
    if sections is None:
        return None, "(model answer unusable: drafted sections left as input lists)"
    return sections, None


def assemble(monday: datetime, c: dict, p: dict, t: dict, m: dict, r: dict, sections, note) -> str:
    out = [f"# CEO WEEKLY REVIEW: Week of {monday.date().isoformat()} (DRAFT)", ""]
    moves = "\n".join(f"- {x}" for x in p["moves"])
    for heading, needs in SECTIONS:
        out.append(heading)
        out.append("")
        if needs is not None:
            out.append(f"(not drafted: {needs})")
        elif heading == H_PIPELINE:
            if p["missing"]:
                out.append(p["missing"])
            else:
                if sections:
                    out += [sections[0], ""]
                out += [moves, "", "Pipeline Summary as it stands now:", "", p["table"]]
                if note:
                    out += ["", note]
        elif heading == "## Commitments":
            out += [commitments_text(c), "", sieve_line()]
        elif heading == "## Commitments to confirm":
            out.append(r["missing"] or ("\n".join(f"- {x}" for x in r["items"]) or "- none"))
            if not r["missing"]:
                out += ["", "Confirm with `commitments.py review keep <R-id>` or `review drop <R-id>`."]
        elif heading == "## Meetings Held":
            out.append(m["missing"] or ("\n".join(f"- {x}" for x in m["items"]) or "- none"))
        elif heading == "## Active Threads":
            out.append(t["failed"] or ("\n".join(f"- {x}" for x in t["items"]) or "- none"))
        elif heading == H_PRIORITIES:
            if sections:
                out.append(sections[1])
            else:
                fallback = c["next7"]
                out.append("Commitments due in the next 7 days:\n" + "\n".join(f"- {x}" for x in fallback)
                           if fallback else "(not drafted: no input)")
                if note:
                    out += ["", note]
        out.append("")
    out += ["## Sources read", ""] + sources_lines(c, p, t, m, r) + [""]
    return "\n".join(out)


def sources_lines(c: dict, p: dict, t: dict, m: dict, r: dict) -> list[str]:
    def newest(d):
        return d.isoformat() if d else "none"
    cm = (f"- commitments: {len(c['due']) + len(c['done'])} items ({len(c['due'])} due, {len(c['done'])} done), "
          f"newest date {newest(c['newest'])}" if c["register"] else f"- commitments: {c['missing']}, 0 items")
    pl = (f"- pipeline: {p['missing']}, 0 rows" if p["missing"] else
          f"- pipeline: {p['rows']} rows, newest date none (the table carries no date); "
          f"compared with {p['compared'] or 'no earlier draft'}")
    th = f"- threads: {t['failed']}, 0 items" if t["failed"] else f"- threads: {len(t['items'])} active business threads"
    mt = (f"- meetings: {m['missing']}, 0 items" if m["missing"] else
          f"- meetings: {len(m['items'])} held, newest date {newest(m['newest'])}")
    tc = f"- to confirm: {r['missing']}, 0 items" if r["missing"] else f"- to confirm: {len(r['items'])} items"
    return [cm, pl, th, mt, tc, "- dashboard: not read"]


def notify_ready(count: int, target: Path) -> None:
    """HOS-471: one line to the operator's own bot; a failure is said on stderr, never raised."""
    from scripts.utils import telegram_notify

    load_env(ROOT)  # the recipient variables, under systemd too
    # read as scripts/dashboard-telegram-notify.py reads its recipient
    recipient = (os.environ.get("OPS_RADAR_TELEGRAM_TARGET")
                 or os.environ.get("ODIN_CADENCE_TELEGRAM_TARGET")
                 or "")
    if not recipient:
        print("weekly-review-draft: no recipient configured; ready line not sent", file=sys.stderr)
        return
    line = f"Weekly review draft ready: {count} commitments to confirm. {target}"
    # HOS-479: the ready line waits for the next 08:00 morning package; False
    # means not queued, and it goes directly as before.
    from scripts.utils import morning_outbox

    if morning_outbox.add("weekly-review-draft", line, late="next"):
        print("weekly-review-draft: ready line queued for the next 08:00 morning package", file=sys.stderr)
        return
    if not telegram_notify.notify(recipient, line):
        print("weekly-review-draft: ready line not delivered (see telegram_notify log)", file=sys.stderr)


# ============================================================
# Commands
# ============================================================


def cmd_run(args) -> int:
    from scripts.utils import inference_queue
    from scripts.utils.inference_host import InferenceHostUnavailable

    tz = get_default_tz()
    now = datetime.now(tz)
    monday, _ = week_bounds(now)
    try:
        drafts_read = data_path("drafts")
    except Exception as exc:  # DataPathError and its kin: no earlier draft can be named
        print(f"weekly-review-draft: registry name drafts not resolvable: {exc}", file=sys.stderr)
        if not args.dry_run:
            return 1
        drafts_read = None
    # Chosen before the model call: a folder of the same minute gets the next free -2, -3.
    folder = free_folder(drafts_read, now.strftime("%Y-%m-%d-%H%M"))

    c = read_commitments(monday, now, tz)
    p = read_pipeline(drafts_read, folder)
    t = read_threads()
    m = read_meetings(monday, now)
    r = read_to_confirm()

    if args.dry_run:
        for line in sources_lines(c, p, t, m, r):
            print(line[2:])
        print(sieve_line())
        print("dry run: no model call, nothing written")
        return 0
    from scripts.commitments import current_model, empty_slot_line
    model = current_model()
    if not model:
        print(empty_slot_line("weekly-review-draft"), file=sys.stderr)
        return 2

    inputs = {"pipeline": p["missing"] or p["table"], "moves": "\n".join(p["moves"]) or "(none)",
              "commitments": commitments_text(c),
              "meetings": m["missing"] or ("\n".join(m["items"]) or "(none)"),
              "threads": t["failed"] or ("\n".join(t["items"]) or "(none)")}
    prompt = fill_prompt(PROMPT_FILE.read_text(encoding="utf-8"), monday.date().isoformat(), inputs)
    try:
        sections, note = ask_model(prompt, tz, now, model)
    except (inference_queue.QueueRefused, InferenceHostUnavailable) as exc:
        print(f"weekly-review-draft: the inference queue refused: {exc}", file=sys.stderr)
        return 1

    text = assemble(monday, c, p, t, m, r, sections, note)
    try:
        target_dir = data_write_dir("drafts") / folder
        target_dir.mkdir(exist_ok=False)  # never overwrite: a folder made since free_folder fails here
        target = target_dir / DRAFT_FILE
        tmp = target.with_suffix(".md.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, target)
    except Exception as exc:  # DataPathError, FileExistsError, OSError: the draft cannot be written
        print(f"weekly-review-draft: draft not written: {exc}", file=sys.stderr)
        return 1
    print(f"weekly-review-draft: written {target}")
    try:
        notify_ready(len(r["items"]), target)
    except Exception as exc:  # load_env or the notifier itself: the draft is written, the run stands
        print(f"weekly-review-draft: ready line not sent: {type(exc).__name__}: {exc}", file=sys.stderr)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Weekly review draft from records and the local model (HOS-443).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="build and save the draft")
    run.add_argument("--dry-run", action="store_true", help="print each input's count; no model call, no write")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return cmd_run(args)


if __name__ == "__main__":
    sys.exit(main())
